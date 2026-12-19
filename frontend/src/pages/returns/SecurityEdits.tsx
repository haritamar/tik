import { Box, Stack, Text, TextInput } from "@mantine/core";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { api, ApiFailure, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import type { components } from "../../api/schema";
import { useNotAdmin } from "../../auth/useMe";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatNumber } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { useFactValue } from "../../portfolio/useSecurityQuestions";
import { token } from "../../theme/theme";
import { CardSkeleton, CardTitle, ErrorState } from "../common";
import { CurrencyForm } from "../dataPage/CurrencyForm";
import { type Security, usePortfolioScope, useSecurities } from "../dataPage/dataApi";
import { ActionButton, AdminOnlyEdits, errorCode, Note } from "../dataPage/ui";
import { todayIso } from "../transactions/filters";
import { ClassificationSection } from "./ClassificationSection";
import { FUND_KINDS, FundDetails } from "./FundDetails";
import { SecuritySplits } from "./SecuritySplits";
import { TagsSection } from "./TagsSection";

// The drawer's prices: where they come from (the ticker) and the latest one stored, with the
// ticker and a manual price editable by a manager. Securities are shared by every portfolio,
// and the drawer says so.

type PriceUnit = components["schemas"]["PriceUnit"];

const PRICE = /^\d+(\.\d+)?$/;
/** The earliest day the server takes a price for. */
export const EARLIEST = "1970-01-01";

/** A positive decimal string, as typed (the API takes money and prices as strings). */
export function validPrice(text: string): boolean {
  return PRICE.test(text) && /[1-9]/.test(text);
}

/** Hundredths (agorot) to whole units, by moving the decimal point: no arithmetic, no float. */
export function hundredthsToMajor(text: string): string {
  const [whole = "", fraction = ""] = text.split(".");
  const digits = whole.padStart(3, "0");
  const major = digits.slice(0, -2).replace(/^0+(?=\d)/, "");
  const minor = (digits.slice(-2) + fraction).replace(/0+$/, "");
  return minor ? `${major}.${minor}` : major;
}

/** Whether two names differ in nothing a reader sees (direction marks and spacing aside). */
function looksSame(one: string, other: string): boolean {
  const seen = (name: string) =>
    name
      .replace(/\p{Cf}/gu, "")
      .replace(/\s+/g, " ")
      .trim();
  return seen(one) === seen(other);
}

/** How a price reads in its unit: "10,125 agorot", "₪101.25", "$12.50". */
function usePriceText() {
  const { t } = useTranslation();
  const { language } = useLanguage();
  return (close: string, unit: PriceUnit, currency: string) => {
    if (unit !== "agorot") return formatMoney(close, currency, language, { amount: "single" });
    const price = formatNumber(close, language, Math.min(close.split(".")[1]?.length ?? 0, 4));
    return currency === "ILS"
      ? t("security.priceAgorot", { price })
      : t("security.priceHundredths", { price, currency });
  };
}

function useSecurityEdits(securityId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  // A ticker or a price moves values everywhere, so the portfolio's queries are all refetched.
  const refresh = () => {
    void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
  };
  const path = { ...forPortfolio(portfolioId).params, path: { security_id: securityId } };
  const ticker = useMutation({
    mutationFn: async (value: string | null) =>
      unwrap(
        await api.PATCH("/api/securities/{security_id}", { params: path, body: { ticker: value } }),
      ),
    onSuccess: refresh,
  });
  // The answer that it has no Yahoo ticker (old#565), or its undo: Data's ticker question follows it.
  const noTicker = useMutation({
    mutationFn: async (value: boolean) =>
      unwrap(
        await api.PATCH("/api/securities/{security_id}", {
          params: path,
          body: { no_ticker: value },
        }),
      ),
    onSuccess: refresh,
  });
  const price = useMutation({
    mutationFn: async (body: { date: string; close: string; confirm: boolean }) =>
      unwrap(await api.POST("/api/securities/{security_id}/prices", { params: path, body })),
    onSuccess: refresh,
  });
  return { ticker, noTicker, price };
}

function ErrorNote({ error }: { error: unknown }) {
  const { t } = useTranslation();
  const code = errorCode(error);
  return (
    <Note tone="loss" role="alert">
      {t(`security.errors.${code}`, {
        defaultValue: t(`data.errors.${code}`, { defaultValue: t("data.errors.unknown") }),
      })}
    </Note>
  );
}

/** Undo the answer that the security has no Yahoo ticker: Data asks for its ticker again. */
function UndoNoTicker({ securityId }: { securityId: number }) {
  const { t } = useTranslation();
  const { noTicker } = useSecurityEdits(securityId);
  return (
    <Stack gap={8}>
      <ActionButton
        style={{ alignSelf: "flex-start" }}
        loading={noTicker.isPending}
        onClick={() => {
          noTicker.mutate(false);
        }}
      >
        {t("security.undoNoTicker")}
      </ActionButton>
      {noTicker.isError && <ErrorNote error={noTicker.error} />}
    </Stack>
  );
}

/** What to send to keep the ticker as it is: a default stays a default. With a unit that changed,
 * that is the reset. */
function sameTicker(security: Security): string | null {
  return security.ticker_origin === "set" ? security.ticker : null;
}

/** A ticker's change or reset removes fetched prices for everyone, so it is said and confirmed. */
function ConfirmTicker({
  security,
  question,
  next,
  yes,
  onSaved,
  onBack,
}: {
  security: Security;
  question: string;
  next: string | null;
  yes: string;
  onSaved: () => void;
  onBack: () => void;
}) {
  const { t } = useTranslation();
  const { ticker } = useSecurityEdits(security.id);
  return (
    <Stack gap={8}>
      <Note tone="warn" role="alert">
        {question}
        {security.ticker !== null &&
          ` ${t(security.unit_changed ? "security.pricesGo" : "security.pricesGoUnlessSame")}`}
      </Note>
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        <ActionButton
          primary
          loading={ticker.isPending}
          onClick={() => {
            ticker.mutate(next, { onSuccess: onSaved });
          }}
        >
          {yes}
        </ActionButton>
        <ActionButton onClick={onBack}>{t("security.back")}</ActionButton>
      </Box>
      {ticker.isError && <ErrorNote error={ticker.error} />}
    </Stack>
  );
}

/** The refresh refuses a ticker whose unit changed until the prices in the old one are dropped. */
function ResetTicker({ security, onSaved }: { security: Security; onSaved: () => void }) {
  const { t } = useTranslation();
  const [confirming, setConfirming] = useState(false);
  if (confirming)
    return (
      <ConfirmTicker
        security={security}
        question={t("security.tickerConfirmReset", { from: security.ticker })}
        next={sameTicker(security)}
        yes={t("security.confirmReset")}
        onSaved={onSaved}
        onBack={() => {
          setConfirming(false);
        }}
      />
    );
  return (
    <ActionButton
      style={{ alignSelf: "flex-start" }}
      onClick={() => {
        setConfirming(true);
      }}
    >
      {t("security.resetTicker")}
    </ActionButton>
  );
}

function TickerForm({
  security,
  onSaved,
  onCancel,
}: {
  security: Security;
  onSaved: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const [value, setValue] = useState(security.ticker ?? "");
  const [confirming, setConfirming] = useState(false);
  const next = value.trim() || null;
  const from = security.ticker;
  // The server reads a ticker in any case.
  const unchanged = (next ?? "").toUpperCase() === (from ?? "").toUpperCase();
  const question = !next
    ? t("security.tickerConfirmClear", { from })
    : from
      ? t("security.tickerConfirm", { from, to: next })
      : t("security.tickerConfirmNew", { to: next });

  if (confirming)
    return (
      <ConfirmTicker
        security={security}
        question={unchanged ? t("security.tickerConfirmReset", { from }) : question}
        next={unchanged ? sameTicker(security) : next}
        yes={t(unchanged ? "security.confirmReset" : "security.confirmChange")}
        onSaved={onSaved}
        onBack={() => {
          setConfirming(false);
        }}
      />
    );
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        // An unchanged one has nothing to save, unless it is the reset its changed unit needs.
        if (unchanged && !(from && security.unit_changed)) onCancel();
        else setConfirming(true);
      }}
    >
      <Stack gap={8}>
        <TextInput
          label={t("security.tickerLabel")}
          description={t("security.tickerHint")}
          value={value}
          dir="ltr"
          onChange={(e) => {
            setValue(e.currentTarget.value);
          }}
        />
        <Text fz={13} c={token("muted")}>
          {t(from && security.unit_changed ? "security.tickerNoteReset" : "security.tickerNote")}
        </Text>
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <ActionButton primary type="submit">
            {t("security.saveTicker")}
          </ActionButton>
          <ActionButton onClick={onCancel}>{t("security.cancel")}</ActionButton>
        </Box>
      </Stack>
    </form>
  );
}

function PriceForm({ security, currency }: { security: Security; currency: string }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const priceText = usePriceText();
  const { price } = useSecurityEdits(security.id);
  const today = todayIso();
  const [date, setDate] = useState(today);
  const [close, setClose] = useState("");
  const [tried, setTried] = useState(false);
  const [saved, setSaved] = useState<string | null>(null);
  const text = close.trim();
  const valid = validPrice(text);
  let dateError: string | undefined;
  if (tried && !date) dateError = t("security.noDate");
  else if (date && date > today) dateError = t("security.futureDate");
  else if (date && date < EARLIEST) dateError = t("security.earlyDate");
  const agorot = security.price_unit === "agorot";
  const unit = agorot
    ? currency === "ILS"
      ? t("security.agorot")
      : t("security.hundredths", { currency })
    : currency;
  const mismatch =
    price.error instanceof ApiFailure && price.error.code === "unit_mismatch"
      ? price.error.details
      : null;

  const send = (confirm: boolean) => {
    price.mutate(
      { date, close: text, confirm },
      {
        onSuccess: (p) => {
          setSaved(p.date);
          setClose("");
          setTried(false);
        },
      },
    );
  };
  const edited = () => {
    setSaved(null);
    price.reset();
  };

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        setTried(true);
        setSaved(null);
        if (!valid || !date || date > today || date < EARLIEST) return;
        send(false);
      }}
      noValidate
    >
      <Stack gap={8}>
        <Text fz={13} c={token("muted")}>
          {t("security.manualNote")}
        </Text>
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10, alignItems: "flex-start" }}>
          <TextInput
            type="date"
            label={t("security.date")}
            value={date}
            min={EARLIEST}
            max={today}
            onChange={(e) => {
              setDate(e.currentTarget.value);
              edited();
            }}
            error={dateError}
            style={{ flex: "0 1 180px" }}
          />
          <TextInput
            label={t("security.priceIn", { unit })}
            value={close}
            inputMode="decimal"
            dir="ltr"
            onChange={(e) => {
              setClose(e.currentTarget.value);
              edited();
            }}
            error={tried && !valid ? t("security.badPrice") : undefined}
            description={
              agorot && valid
                ? t("security.equals", {
                    amount: formatMoney(hundredthsToMajor(text), currency, language, {
                      amount: "single",
                    }),
                  })
                : undefined
            }
            style={{ flex: "0 1 180px" }}
          />
        </Box>
        <ActionButton
          primary
          type="submit"
          loading={price.isPending}
          style={{ alignSelf: "flex-start" }}
        >
          {t("security.savePrice")}
        </ActionButton>
        <div role="status">
          {saved && (
            <Note tone="gain">{t("security.priceSaved", { date: formatDate(saved) })}</Note>
          )}
        </div>
        {mismatch ? (
          <Stack gap={8}>
            <Note tone="warn" role="alert">
              {t(mismatch.agorot === true ? "security.mismatchAgorot" : "security.mismatchOther", {
                nearest: priceText(
                  String(mismatch.nearest_close),
                  mismatch.nearest_unit as PriceUnit,
                  String(mismatch.nearest_currency),
                ),
                date: formatDate(String(mismatch.nearest_date)),
              })}
            </Note>
            <ActionButton
              style={{ alignSelf: "flex-start" }}
              loading={price.isPending}
              onClick={() => {
                send(true);
              }}
            >
              {t("security.saveAnyway")}
            </ActionButton>
          </Stack>
        ) : (
          price.isError && <ErrorNote error={price.error} />
        )}
      </Stack>
    </form>
  );
}

/** The security's ticker and latest price; a manager can change the ticker or enter a price. */
export function SecurityEdits({
  securityId,
  section,
}: {
  securityId: number;
  /** Open scrolled to (and focused on) this part, once it shows. */
  section?: "fund" | undefined;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const { canManage } = usePortfolioScope();
  const { current } = usePortfolio();
  const notAdmin = useNotAdmin(); // securities are shared: only the administrator edits them
  const canEdit = canManage && !notAdmin;
  const priceText = usePriceText();
  const factValue = useFactValue();
  const securities = useSecurities();
  const [editingTicker, setEditingTicker] = useState(false);
  const [tickerSaved, setTickerSaved] = useState(false);
  const security = securities.data?.find((s) => s.id === securityId);

  let body;
  if (securities.isPending) body = <CardSkeleton lines={2} />;
  else if (securities.isError) body = <ErrorState retry={() => void securities.refetch()} />;
  else if (!security)
    body = (
      <Note tone="loss" role="alert">
        {t("security.loadError")}
      </Note>
    );
  else {
    const sources = security.last_price_sources.map((s) => t(`security.sources.${s}`)).join(", ");
    const latest =
      security.last_price_date && security.last_price !== null && security.last_price_unit
        ? t("security.latestValue", {
            price: priceText(
              security.last_price,
              security.last_price_unit,
              security.last_price_currency ?? security.currency ?? "",
            ),
            date: formatDate(security.last_price_date),
          })
        : null;
    body = (
      <Stack gap={14}>
        <dl style={{ margin: 0, display: "flex", flexDirection: "column", gap: 8, fontSize: 14 }}>
          {!looksSame(security.report_name, security.name) && (
            <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px" }}>
              <dt style={{ color: token("muted") }}>{t("security.reportName")}</dt>
              <dd style={{ margin: 0 }}>
                <bdi>{security.report_name}</bdi>
              </dd>
            </div>
          )}
          <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px" }}>
            <dt style={{ color: token("muted") }}>{t("security.kind")}</dt>
            <dd style={{ margin: 0 }}>{t(`security.kinds.${security.kind}`)}</dd>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px" }}>
            <dt style={{ color: token("muted") }}>{t("security.currency")}</dt>
            <dd style={{ margin: 0 }}>
              {security.currency ?? (
                <span style={{ color: token("warn"), fontWeight: 600 }}>
                  {t("security.currencyUnknown")}
                </span>
              )}
            </dd>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px" }}>
            <dt style={{ color: token("muted") }}>{t("security.ticker")}</dt>
            <dd style={{ margin: 0 }}>
              {security.ticker ? (
                <>
                  <bdi dir="ltr" style={{ fontWeight: 600 }}>
                    {security.ticker}
                  </bdi>
                  {security.ticker_origin && (
                    <span style={{ color: token("muted") }}>
                      {" · "}
                      {t(`security.origins.${security.ticker_origin}`, {
                        defaultValue: security.ticker_origin,
                      })}
                    </span>
                  )}
                </>
              ) : security.no_ticker ? (
                t("security.noYahooTicker")
              ) : (
                t("security.noTicker")
              )}
            </dd>
          </div>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px" }}>
            <dt style={{ color: token("muted") }}>{t("security.lastPrice")}</dt>
            <dd style={{ margin: 0 }}>
              {latest ? (
                <>
                  <bdi>{latest}</bdi>
                  {sources && <span style={{ color: token("muted") }}>{` · ${sources}`}</span>}
                </>
              ) : (
                t("security.noPrice")
              )}
            </dd>
          </div>
        </dl>
        {security.unit_changed && security.ticker && (
          <Note tone="warn">{t("security.unitChanged", { ticker: security.ticker })}</Note>
        )}
        {security.checked.map((c) => (
          <Note key={`${c.field}-${c.value}`} tone="warn">
            {t(
              c.field === "currency" && security.currency !== null
                ? "security.checkedCurrency"
                : "security.checked",
              { field: t(`securityFields.${c.field}`), value: factValue(c.field, c.value) },
            )}
          </Note>
        ))}
        {security.currency !== null && security.overruled_currencies.length > 0 && (
          <Text fz={13} c={token("muted")}>
            {t("security.overruledCurrency", {
              reported: new Intl.ListFormat(language, { type: "conjunction" }).format(
                security.overruled_currencies,
              ),
              stored: security.currency,
            })}
          </Text>
        )}
        {security.abroad_prices && (
          <Text fz={13} c={token("muted")}>
            {t("security.abroadPrices", {
              first: formatDate(security.abroad_prices.first),
              last: formatDate(security.abroad_prices.last),
              place: t(`security.places.${security.abroad_prices.place ?? "other"}`, {
                defaultValue: t("security.places.other"),
              }),
            })}
          </Text>
        )}
        {security.currency === null && (
          <Stack gap={8}>
            <Text fz={14}>
              {t(
                canEdit
                  ? "security.currencyWhy"
                  : notAdmin
                    ? "security.currencyAsked"
                    : "security.currencyOnData",
              )}
            </Text>
            {canEdit && <CurrencyForm securityId={security.id} />}
          </Stack>
        )}
        {security.currency !== null && security.currency_source === null && (
          <Stack gap={8}>
            <Text fz={14}>
              {t(canEdit ? "security.currencyAssumed" : "security.currencyAssumedRead")}
            </Text>
            {canEdit && <CurrencyForm securityId={security.id} initial={security.currency} />}
          </Stack>
        )}
        {security.currency_source === "manual" && (
          <Stack gap={8}>
            <Text fz={14}>
              {t(canEdit ? "security.currencyPicked" : "security.currencyPickedRead")}
            </Text>
            {canEdit && <CurrencyForm securityId={security.id} initial={security.currency ?? ""} />}
          </Stack>
        )}
        {canEdit ? (
          <>
            <Note tone="warn">{t("security.shared")}</Note>
            {editingTicker ? (
              <TickerForm
                security={security}
                onSaved={() => {
                  setEditingTicker(false);
                  setTickerSaved(true);
                }}
                onCancel={() => {
                  setEditingTicker(false);
                }}
              />
            ) : (
              <>
                {security.unit_changed && security.ticker && (
                  <ResetTicker
                    security={security}
                    onSaved={() => {
                      setTickerSaved(true);
                    }}
                  />
                )}
                <ActionButton
                  style={{ alignSelf: "flex-start" }}
                  onClick={() => {
                    setEditingTicker(true);
                    setTickerSaved(false);
                  }}
                >
                  {t("security.changeTicker")}
                </ActionButton>
              </>
            )}
            <div role="status">
              {tickerSaved && <Note tone="gain">{t("security.tickerSaved")}</Note>}
            </div>
            {security.no_ticker && !security.ticker && <UndoNoTicker securityId={security.id} />}
            <Stack gap={8}>
              <CardTitle>{t("security.manualTitle")}</CardTitle>
              {security.currency ? (
                <PriceForm security={security} currency={security.currency} />
              ) : (
                <Text fz={14} c={token("muted")}>
                  {t("security.noCurrency")}
                </Text>
              )}
            </Stack>
          </>
        ) : canManage ? (
          <AdminOnlyEdits />
        ) : (
          <Text fz={13} c={token("muted")}>
            {t(current?.is_demo ? "demo.fixed" : "security.managerOnly")}
          </Text>
        )}
        <SecuritySplits securityId={security.id} canEdit={canEdit} />
      </Stack>
    );
  }
  return (
    <Stack gap={20} data-fb="prices-section">
      <Stack gap={10}>
        <CardTitle>{t("security.prices")}</CardTitle>
        {body}
      </Stack>
      {security && FUND_KINDS.includes(security.kind) && (
        <FundDetails securityId={security.id} kind={security.kind} reveal={section === "fund"} />
      )}
      {security && <ClassificationSection securityId={security.id} />}
      {security && <TagsSection securityId={security.id} />}
    </Stack>
  );
}
