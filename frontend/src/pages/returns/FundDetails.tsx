import { Box, Stack, Text, TextInput } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { api, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import type { components } from "../../api/schema";
import { useNotAdmin } from "../../auth/useMe";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatNumber } from "../../lib/format";
import { token } from "../../theme/theme";
import { CardSkeleton, CardTitle, ErrorState } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton, AdminOnlyEdits, errorCode, Note } from "../dataPage/ui";
import { todayIso } from "../transactions/filters";

// The drawer's fund details: a fund's yearly fee and its equity, FX and bond exposure for today,
// each with where it came from (and "estimated" when it is a guess), and a manager's manual
// entry, which outranks every other source. A figure no source has reads "unknown", never 0%.
// The figures come from the backend's resolver; nothing is worked out here.

type Details = components["schemas"]["FundDetailsOut"];
type Figure = components["schemas"]["FundFigureOut"];
type Manual = components["schemas"]["FundManualIn"];
type Kind = components["schemas"]["SecurityKind"];

/** The kinds the resolver has figures for. */
export const FUND_KINDS: readonly Kind[] = ["etf", "mutual_fund", "money_market"];

const DECIMAL = /^-?\d+(\.\d+)?$/;
/** The longest bounded text the form sends for the source link (the column's size). */
const URL_MAX = 1000;

/** A percent as the page shows it: the API's exact decimal, at most 4 places, never rounded up. */
export function usePercent() {
  const { language } = useLanguage();
  return (value: string) => {
    const places = Math.min(value.split(".")[1]?.length ?? 0, 4);
    return `${formatNumber(value, language, places)}%`;
  };
}

function useFundQuery(securityId: number) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "securities", securityId, "fund"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/securities/{security_id}/fund", {
          params: { ...forPortfolio(portfolioId).params, path: { security_id: securityId } },
        }),
      ),
  });
}

function useFundEdits(securityId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const params = { ...forPortfolio(portfolioId).params, path: { security_id: securityId } };
  // The figures move Costs and Allocation and the Data question, so every query is refetched.
  const refresh = () => {
    void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
  };
  const save = useMutation({
    mutationFn: async (body: Manual) =>
      unwrap(await api.PUT("/api/securities/{security_id}/fund", { params, body })),
    onSuccess: refresh,
  });
  const clear = useMutation({
    mutationFn: async () =>
      unwrap(await api.DELETE("/api/securities/{security_id}/fund", { params })),
    onSuccess: refresh,
  });
  return { save, clear };
}

function Row({ label, figure }: { label: string; figure: Figure | null }) {
  const { t } = useTranslation();
  const percent = usePercent();
  return (
    <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px", alignItems: "baseline" }}>
      <dt style={{ color: token("muted") }}>{label}</dt>
      <dd style={{ margin: 0 }}>
        {figure === null ? (
          <span style={{ color: token("muted") }}>{t("fund.unknown")}</span>
        ) : (
          <>
            <bdi dir="ltr" style={{ fontWeight: 600 }}>
              {percent(figure.pct)}
            </bdi>
            <span style={{ color: token("muted") }}>
              {" · "}
              {t(`fund.basis.${figure.basis}`)}
              {figure.as_of ? ` · ${t("fund.asOf", { date: formatDate(figure.as_of) })}` : ""}
            </span>
            {figure.estimated && (
              <span style={{ color: token("warn"), fontWeight: 600 }}>
                {" · "}
                {t("fund.estimated")}
              </span>
            )}
          </>
        )}
      </dd>
    </div>
  );
}

/** A typed percent is empty (no figure) or a plain decimal; the server checks the range. */
export function validPercent(text: string): boolean {
  const v = text.trim();
  return v === "" || DECIMAL.test(v);
}

function ManualForm({
  securityId,
  kind,
  details,
  onDone,
}: {
  securityId: number;
  kind: Kind;
  details: Details;
  onDone: () => void;
}) {
  const { t } = useTranslation();
  const { save, clear } = useFundEdits(securityId);
  const m = details.manual;
  const [fee, setFee] = useState(m?.fee_pct ?? "");
  const [equity, setEquity] = useState(m?.equity_exposure_pct ?? "");
  const [fx, setFx] = useState(m?.fx_exposure_pct ?? "");
  const [bonds, setBonds] = useState(m?.bond_exposure_pct ?? "");
  const [url, setUrl] = useState(m?.source_url ?? "");
  const [asOf, setAsOf] = useState(m?.as_of ?? "");
  const [tried, setTried] = useState(false);
  const today = todayIso();
  const bad = (text: string) => tried && !validPercent(text);
  const badText = t("fund.badNumber");
  const valid =
    validPercent(fee) && validPercent(equity) && validPercent(fx) && validPercent(bonds);
  const blank = (text: string) => (text.trim() === "" ? null : text.trim());
  const edited = () => {
    save.reset();
    clear.reset();
  };
  const field = (
    label: string,
    value: string,
    set: (v: string) => void,
    description?: string,
  ): ReactNode => (
    <TextInput
      label={label}
      description={description}
      value={value}
      inputMode="decimal"
      dir="ltr"
      onChange={(e) => {
        set(e.currentTarget.value);
        edited();
      }}
      error={bad(value) ? badText : undefined}
    />
  );
  const failure = save.error ?? clear.error;
  return (
    <form
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        setTried(true);
        if (!valid) return;
        save.mutate(
          {
            fee_pct: blank(fee),
            equity_exposure_pct: blank(equity),
            fx_exposure_pct: blank(fx),
            bond_exposure_pct: blank(bonds),
            source_url: blank(url),
            as_of: asOf || null,
          },
          { onSuccess: onDone },
        );
      }}
    >
      <Stack gap={10}>
        <Text fz={13} c={token("muted")}>
          {t("fund.formNote")}
        </Text>
        {field(
          t("fund.feeLabel"),
          fee,
          setFee,
          t(kind === "etf" ? "fund.feeHintEtf" : "fund.feeHintMutual"),
        )}
        {field(t("fund.equityLabel"), equity, setEquity, t("fund.exposureHint"))}
        {field(t("fund.fxLabel"), fx, setFx)}
        {field(t("fund.bondsLabel"), bonds, setBonds, t("fund.exposureHint"))}
        <TextInput
          label={t("fund.urlLabel")}
          description={t("fund.urlHint")}
          value={url}
          dir="ltr"
          maxLength={URL_MAX}
          onChange={(e) => {
            setUrl(e.currentTarget.value);
            edited();
          }}
        />
        <TextInput
          type="date"
          label={t("fund.asOfLabel")}
          value={asOf}
          max={today}
          onChange={(e) => {
            setAsOf(e.currentTarget.value);
            edited();
          }}
          style={{ maxWidth: 200 }}
        />
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <ActionButton primary type="submit" loading={save.isPending}>
            {t("fund.save")}
          </ActionButton>
          {m !== null && (
            <ActionButton
              loading={clear.isPending}
              onClick={() => {
                clear.mutate(undefined, { onSuccess: onDone });
              }}
            >
              {t("fund.clear")}
            </ActionButton>
          )}
          <ActionButton onClick={onDone}>{t("security.cancel")}</ActionButton>
        </Box>
        {failure && (
          <Note tone="loss" role="alert">
            {t(`fund.errors.${errorCode(failure)}`, {
              defaultValue: t(`data.errors.${errorCode(failure)}`, {
                defaultValue: t("data.errors.unknown"),
              }),
            })}
          </Note>
        )}
      </Stack>
    </form>
  );
}

/** A fund's fee and exposure with their sources; a manager can enter or clear them by hand. */
export function FundDetails({
  securityId,
  kind,
  reveal = false,
}: {
  securityId: number;
  kind: Kind;
  /** Scroll to this section and focus it when it shows (a link that points here). */
  reveal?: boolean;
}) {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin(); // shared data: only the administrator edits it
  const query = useFundQuery(securityId);
  const [editing, setEditing] = useState(false);
  const [saved, setSaved] = useState(false);
  const section = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!reveal || !section.current) return;
    // jsdom has no scrollIntoView.
    const el: Pick<HTMLElement, "focus"> & Partial<Pick<HTMLElement, "scrollIntoView">> =
      section.current;
    el.scrollIntoView?.({ block: "start" });
    // The drawer moves focus to its close button as it opens: take it back after that.
    const timer = window.setTimeout(() => {
      el.focus({ preventScroll: true });
    }, 100);
    return () => {
      window.clearTimeout(timer);
    };
  }, [reveal]);

  let body: ReactNode;
  if (query.isPending) body = <CardSkeleton lines={3} />;
  else if (query.isError) body = <ErrorState retry={() => void query.refetch()} />;
  else {
    const d = query.data;
    body = (
      <Stack gap={12}>
        <dl style={{ margin: 0, display: "flex", flexDirection: "column", gap: 8, fontSize: 14 }}>
          <Row label={t("fund.fee")} figure={d.fee} />
          <Row label={t("fund.equity")} figure={d.equity} />
          <Row label={t("fund.fx")} figure={d.fx} />
          {d.bonds && <Row label={t("fund.bonds")} figure={d.bonds} />}
        </dl>
        {d.manual?.source_url && (
          <Text fz={13} c={token("muted")}>
            {t("fund.source")}{" "}
            <bdi dir="ltr" style={{ overflowWrap: "anywhere" }}>
              {d.manual.source_url}
            </bdi>
          </Text>
        )}
        {canManage && notAdmin && <AdminOnlyEdits />}
        {canManage &&
          !notAdmin &&
          (editing ? (
            <ManualForm
              key={d.manual ? "manual" : "none"}
              securityId={securityId}
              kind={kind}
              details={d}
              onDone={() => {
                setEditing(false);
                setSaved(true);
              }}
            />
          ) : (
            <>
              <ActionButton
                style={{ alignSelf: "flex-start" }}
                onClick={() => {
                  setEditing(true);
                  setSaved(false);
                }}
              >
                {d.manual ? t("fund.edit") : t("fund.enter")}
              </ActionButton>
              <div role="status">{saved && <Note tone="gain">{t("fund.saved")}</Note>}</div>
            </>
          ))}
      </Stack>
    );
  }
  return (
    <Stack gap={10} data-fb="fund-section" ref={section} tabIndex={-1} style={{ outline: "none" }}>
      <CardTitle>{t("fund.title")}</CardTitle>
      {body}
    </Stack>
  );
}
