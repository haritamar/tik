import { Box, Stack, Text, TextInput } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { api, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { CardSkeleton, CardTitle } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import { todayIso } from "../transactions/filters";

// Stock splits stored for the security (the price source's and the ones recorded by hand), and, for
// who may edit the security, a form to record one the price source doesn't list. Securities are shared by every portfolio.

const RATIO = /^\d+(\.\d{1,12})?$/;
const EARLIEST = "1970-01-01";

/** A positive ratio other than 1, as typed (the server checks it again). */
export function validRatio(text: string): boolean {
  return RATIO.test(text) && /[1-9]/.test(text) && !/^0*1(\.0*)?$/.test(text);
}

export function SecuritySplits({
  securityId,
  canEdit,
}: {
  securityId: number;
  /** Otherwise the list only, with nothing to record or remove. */
  canEdit: boolean;
}) {
  const { t } = useTranslation();
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const params = { ...forPortfolio(portfolioId).params, path: { security_id: securityId } };
  const splitsKey = [...portfolioKey(portfolioId), "security-splits", securityId];
  const today = todayIso();
  const [date, setDate] = useState("");
  const [ratio, setRatio] = useState("");
  const [tried, setTried] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [saved, setSaved] = useState(false);

  const splits = useQuery({
    queryKey: splitsKey,
    queryFn: async () => unwrap(await api.GET("/api/securities/{security_id}/splits", { params })),
  });
  // A split moves values everywhere, so the portfolio's queries are all refetched.
  const refresh = () => {
    void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
  };
  const add = useMutation({
    mutationFn: async (body: { date: string; ratio: string }) =>
      unwrap(await api.POST("/api/securities/{security_id}/splits", { params, body })),
    onSuccess: refresh,
  });
  const remove = useMutation({
    mutationFn: async (day: string) => {
      const result = await api.DELETE("/api/securities/{security_id}/splits/{day}", {
        params: { ...params, path: { security_id: securityId, day } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });

  const text = ratio.trim();
  const dateError =
    tried && !date
      ? t("security.noDate")
      : date > today
        ? t("security.futureDate")
        : date && date < EARLIEST
          ? t("security.earlyDate")
          : undefined;
  const ratioError = tried && !validRatio(text) ? t("security.splitBadRatio") : undefined;
  const failed = add.isError ? add.error : remove.isError ? remove.error : null;

  const edited = () => {
    setSaved(false);
    setConfirming(false);
    add.reset();
  };

  return (
    <Stack gap={8} data-fb="splits-section">
      <CardTitle>{t("security.splitsTitle")}</CardTitle>
      <Text fz={13} c={token("muted")}>
        {t(canEdit ? "security.splitsNote" : "security.splitsNoteRead")}
      </Text>
      {splits.isPending ? (
        <CardSkeleton lines={1} />
      ) : splits.isError ? (
        <Note tone="loss" role="alert">
          {t("security.splitsLoadError")}
        </Note>
      ) : splits.data.length === 0 ? (
        <Text fz={14} c={token("muted")}>
          {t("security.splitsNone")}
        </Text>
      ) : (
        <ul style={{ margin: 0, paddingInlineStart: 18, fontSize: 14 }}>
          {splits.data.map((s) => (
            <li key={s.date} style={{ marginBottom: 4 }}>
              {t("security.splitRow", { date: formatDate(s.date), ratio: s.ratio })}
              <span style={{ color: token("muted") }}>
                {` · ${t(s.source === "manual" ? "security.splitManual" : "security.splitFetched")}`}
              </span>
              {canEdit && s.source === "manual" && (
                <ActionButton
                  style={{ marginInlineStart: 8 }}
                  loading={remove.isPending && remove.variables === s.date}
                  onClick={() => {
                    setSaved(false);
                    remove.mutate(s.date);
                  }}
                >
                  {t("security.splitUndo", { date: formatDate(s.date) })}
                </ActionButton>
              )}
            </li>
          ))}
        </ul>
      )}
      {canEdit && (
        <>
          <form
            noValidate
            onSubmit={(e) => {
              e.preventDefault();
              setTried(true);
              setSaved(false);
              if (!date || date > today || date < EARLIEST || !validRatio(text)) return;
              setConfirming(true);
            }}
          >
            <Stack gap={8}>
              <Text fz={13} c={token("muted")}>
                {t("security.splitRatioExplain")}
              </Text>
              <Box style={{ display: "flex", flexWrap: "wrap", gap: 10, alignItems: "flex-start" }}>
                <TextInput
                  type="date"
                  label={t("security.splitDate")}
                  description={t("security.splitDateHint")}
                  value={date}
                  min={EARLIEST}
                  max={today}
                  onChange={(e) => {
                    setDate(e.currentTarget.value);
                    edited();
                  }}
                  error={dateError}
                  style={{ flex: "0 1 200px" }}
                />
                <TextInput
                  label={t("security.splitRatio")}
                  value={ratio}
                  inputMode="decimal"
                  dir="ltr"
                  onChange={(e) => {
                    setRatio(e.currentTarget.value);
                    edited();
                  }}
                  error={ratioError}
                  style={{ flex: "0 1 160px" }}
                />
              </Box>
              {!confirming && (
                <ActionButton primary type="submit" style={{ alignSelf: "flex-start" }}>
                  {t("security.splitRecord")}
                </ActionButton>
              )}
            </Stack>
          </form>
          {confirming && (
            <Stack gap={8}>
              <Note tone="warn" role="alert">
                {t("security.splitConfirm", { date: formatDate(date), ratio: text })}
              </Note>
              <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                <ActionButton
                  primary
                  loading={add.isPending}
                  onClick={() => {
                    add.mutate(
                      { date, ratio: text },
                      {
                        onSuccess: () => {
                          setConfirming(false);
                          setSaved(true);
                          setDate("");
                          setRatio("");
                          setTried(false);
                        },
                      },
                    );
                  }}
                >
                  {t("security.confirmChange")}
                </ActionButton>
                <ActionButton
                  onClick={() => {
                    setConfirming(false);
                  }}
                >
                  {t("security.back")}
                </ActionButton>
              </Box>
            </Stack>
          )}
          <div role="status">{saved && <Note tone="gain">{t("security.splitSaved")}</Note>}</div>
          {failed && (
            <Note tone="loss" role="alert">
              {t(`security.errors.${errorCode(failed)}`, {
                defaultValue: t(`data.errors.${errorCode(failed)}`, {
                  defaultValue: t("data.errors.unknown"),
                }),
              })}
            </Note>
          )}
        </>
      )}
    </Stack>
  );
}
