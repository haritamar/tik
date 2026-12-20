import { Box, NativeSelect, Stack, Text, Textarea, TextInput } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { api, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import type { components } from "../../api/schema";
import { useNotAdmin } from "../../auth/useMe";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import { CardTitle } from "../common";
import { CURRENCIES } from "../dataPage/CurrencyForm";
import { type Security, usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import { SourceLinks } from "../SourceLinks";
import { todayIso } from "../transactions/filters";
import { type FactField, useChoiceText, useFactText } from "./factText";

// What people suggest for a security that every portfolio shares (#308): the form, for who manages
// this portfolio and isn't the administrator, what they sent, and the values in use that the
// administrator approved. Nothing here changes a number.

type Schemas = components["schemas"];
type Suggestions = Schemas["SuggestionsOut"];
type Body = Schemas["SuggestionIn"];

const EARLIEST = "1970-01-01";
const NUMBER = /^[-+]?\d+(\.\d+)?$/;
const ON_A_DAY: readonly FactField[] = ["price", "split"];
const PERCENTS: readonly FactField[] = ["fee", "equity", "fx", "bonds"];
const REASON_MAX = 500;

function SuggestionError({ error }: { error: unknown }) {
  const { t } = useTranslation();
  const code = errorCode(error);
  // The checks are those of the administrator's own forms, worded there.
  const known = ["suggestions", "security", "fund", "classification", "data"].map(
    (part) => `${part}.errors.${code}`,
  );
  return (
    <Note tone="loss" role="alert">
      {t([...known, "data.errors.unknown"])}
    </Note>
  );
}

function SuggestForm({
  security,
  options,
  onDone,
  onCancel,
}: {
  security: Security;
  options: Suggestions;
  onDone: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const choiceText = useChoiceText();
  const today = todayIso();
  const [field, setField] = useState<FactField>(options.fields[0] ?? "ticker");
  const [value, setValue] = useState("");
  const [day, setDay] = useState("");
  const [unit, setUnit] = useState(security.price_unit);
  const [link, setLink] = useState("");
  const [reason, setReason] = useState("");
  const [tried, setTried] = useState(false);
  const send = useMutation({
    mutationFn: async (body: Body) =>
      unwrap(
        await api.POST("/api/securities/{security_id}/suggestions", {
          params: { ...forPortfolio(portfolioId).params, path: { security_id: security.id } },
          body,
        }),
      ),
    onSuccess: (found) => {
      client.setQueryData(suggestionsKey(portfolioId, security.id), found);
      onDone();
    },
  });
  const edited = () => {
    send.reset();
  };

  const text = value.trim();
  const onDay = ON_A_DAY.includes(field);
  const isNumber = onDay || PERCENTS.includes(field);
  const badValue = isNumber ? !NUMBER.test(text) : text === "";
  let dayError: string | undefined;
  if (onDay && tried && !day) dayError = t("security.noDate");
  else if (onDay && day > today) dayError = t("security.futureDate");
  else if (onDay && day && day < EARLIEST) dayError = t("security.earlyDate");
  const badLink = !link.trim().startsWith("https://");

  const names = new Intl.DisplayNames([language], { type: "currency" });
  const choices =
    field === "currency"
      ? CURRENCIES.map((c) => ({ value: c, label: `${names.of(c) ?? c} (${c})` }))
      : (field === "manager" ? options.managers : (options.choices[field] ?? [])).map((c) => ({
          value: c,
          label: choiceText(field, c),
        }));
  const label = t(`suggestions.fields.${field}`);
  const currency = security.currency ?? "";
  const valueError = tried && badValue ? t("suggestions.badValue") : undefined;
  return (
    <form
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        setTried(true);
        if (badValue || badLink || send.isPending) return;
        if (onDay && (!day || dayError !== undefined)) return;
        send.mutate({
          field,
          value: text,
          day: onDay ? day : null,
          unit: field === "price" ? unit : null,
          link: link.trim(),
          reason: reason.trim(),
        });
      }}
    >
      <Stack gap={10}>
        <Text fz={13} c={token("muted")}>
          {t("suggestions.formNote")}
        </Text>
        <NativeSelect
          label={t("suggestions.fieldLabel")}
          value={field}
          data={options.fields.map((f) => ({ value: f, label: t(`suggestions.fields.${f}`) }))}
          onChange={(e) => {
            setField(e.currentTarget.value as FactField);
            setValue("");
            setTried(false);
            edited();
          }}
        />
        {onDay && (
          <TextInput
            type="date"
            label={t(field === "split" ? "security.splitDate" : "security.date")}
            value={day}
            min={EARLIEST}
            max={today}
            error={dayError}
            onChange={(e) => {
              setDay(e.currentTarget.value);
              edited();
            }}
          />
        )}
        {choices.length > 0 ? (
          <NativeSelect
            label={label}
            value={value}
            error={valueError}
            data={[{ value: "", label: t("suggestions.choose") }, ...choices]}
            onChange={(e) => {
              setValue(e.currentTarget.value);
              edited();
            }}
          />
        ) : (
          <TextInput
            label={
              field === "split"
                ? t("security.splitRatio")
                : PERCENTS.includes(field)
                  ? `${label} (%)`
                  : label
            }
            description={
              field === "ticker"
                ? t("suggestions.tickerHint")
                : field === "split"
                  ? t("security.splitRatioExplain")
                  : undefined
            }
            value={value}
            dir="ltr"
            maxLength={100}
            inputMode={isNumber ? "decimal" : "text"}
            error={valueError}
            onChange={(e) => {
              setValue(e.currentTarget.value);
              edited();
            }}
          />
        )}
        {field === "price" && security.price_unit !== "crypto" && (
          <NativeSelect
            label={t("suggestions.unit")}
            value={unit}
            data={[
              { value: "major", label: names.of(currency) ?? currency },
              {
                value: "agorot",
                label:
                  currency === "ILS"
                    ? t("security.agorot")
                    : t("security.hundredths", { currency }),
              },
            ]}
            onChange={(e) => {
              setUnit(e.currentTarget.value as Security["price_unit"]);
              edited();
            }}
          />
        )}
        <TextInput
          type="url"
          label={t("suggestions.linkLabel")}
          description={t("suggestions.linkHint")}
          value={link}
          dir="ltr"
          maxLength={500}
          error={tried && badLink ? t("suggestions.errors.bad_link") : undefined}
          onChange={(e) => {
            setLink(e.currentTarget.value);
            edited();
          }}
        />
        <Textarea
          label={t("suggestions.reasonLabel")}
          description={t("suggestions.reasonHint")}
          value={reason}
          maxLength={REASON_MAX}
          rows={2}
          onChange={(e) => {
            setReason(e.currentTarget.value);
            edited();
          }}
        />
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <ActionButton primary type="submit" loading={send.isPending}>
            {t("suggestions.send")}
          </ActionButton>
          <ActionButton onClick={onCancel}>{t("security.cancel")}</ActionButton>
        </Box>
        {send.isError && <SuggestionError error={send.error} />}
      </Stack>
    </form>
  );
}

function suggestionsKey(portfolioId: number | null, securityId: number) {
  return portfolioKey(portfolioId, "securities", securityId, "suggestions");
}

const LIST = { margin: 0, paddingInlineStart: 18, fontSize: 14 } as const;

/** The security's suggested changes: what is approved, what this person sent, and the form. */
export function SuggestChange({ security }: { security: Security }) {
  const { t } = useTranslation();
  const { portfolioId, canManage } = usePortfolioScope();
  const isDemo = usePortfolio().current?.is_demo === true;
  const notAdmin = useNotAdmin();
  const factText = useFactText();
  const [writing, setWriting] = useState(false);
  const [sent, setSent] = useState(false);
  const query = useQuery({
    queryKey: suggestionsKey(portfolioId, security.id),
    enabled: portfolioId !== null && !isDemo,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/securities/{security_id}/suggestions", {
          params: { ...forPortfolio(portfolioId).params, path: { security_id: security.id } },
        }),
      ),
  });
  const found = query.data;
  if (!found) return null; // only an addition to the details: they show without it
  const maySend = canManage && notAdmin && found.fields.length > 0;
  if (!maySend && found.approved.length === 0 && found.mine.length === 0) return null;
  return (
    <Stack gap={10} data-fb="suggestions">
      <CardTitle>{t("suggestions.title")}</CardTitle>
      {found.approved.length > 0 && (
        <Stack gap={6}>
          <Text fz={13} c={token("muted")}>
            {t("suggestions.approvedNote")}
          </Text>
          <ul style={LIST}>
            {found.approved.map((a) => (
              <li key={`${a.field} ${a.value.day ?? ""}`}>
                {t(`suggestions.fields.${a.field}`)}: <bdi>{factText(a.field, a.value)}</bdi>
                {a.links.length > 0 && <SourceLinks links={a.links} />}
              </li>
            ))}
          </ul>
        </Stack>
      )}
      {found.mine.length > 0 && (
        <ul aria-label={t("suggestions.mine")} style={LIST}>
          {found.mine.map((m) => (
            <li key={m.id} style={{ marginBottom: 6, overflowWrap: "anywhere" }}>
              {t(`suggestions.fields.${m.field}`)}: <bdi>{factText(m.field, m.suggested)}</bdi>
              <span
                style={{
                  color: token(
                    m.status === "accepted" ? "gain" : m.status === "declined" ? "warn" : "muted",
                  ),
                }}
              >
                {` · ${t(`suggestions.statuses.${m.status}`)}`}
              </span>
              <div style={{ color: token("muted"), fontSize: 13 }}>
                {t("suggestions.sentOn", { date: formatDate(m.sent_at.slice(0, 10)) })}
                {" · "}
                <bdi dir="ltr">{m.link}</bdi>
                {m.reason && (
                  <>
                    {" · "}
                    <bdi>{m.reason}</bdi>
                  </>
                )}
              </div>
            </li>
          ))}
        </ul>
      )}
      <div role="status">{sent && <Note tone="gain">{t("suggestions.sent")}</Note>}</div>
      {maySend &&
        (writing ? (
          <SuggestForm
            security={security}
            options={found}
            onDone={() => {
              setWriting(false);
              setSent(true);
            }}
            onCancel={() => {
              setWriting(false);
            }}
          />
        ) : (
          <ActionButton
            style={{ alignSelf: "flex-start" }}
            onClick={() => {
              setWriting(true);
              setSent(false);
            }}
          >
            {t("suggestions.suggest")}
          </ActionButton>
        ))}
    </Stack>
  );
}
