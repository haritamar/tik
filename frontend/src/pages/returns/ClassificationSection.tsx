import { Box, Checkbox, NativeSelect, Stack, Text, TextInput } from "@mantine/core";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  type AssetClass,
  classText,
  managerLabel,
  type Region,
  REGIONS,
  type Style,
  STYLES,
  TAGGABLE_CLASSES,
} from "../../analytics/classes";
import { useSecurityName } from "../../analytics/securityNames";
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

// The drawer's classification: asset class, region, style and manager, each with where it came
// from in words, and a manager's own tag, which outranks what tik derives. The values come from
// the backend's resolver; nothing is worked out here.

type Details = components["schemas"]["ClassificationDetailsOut"];
type Effective = components["schemas"]["ClassificationOut"];
type Manual = components["schemas"]["ClassificationManualIn"];

const MANAGER_MAX = 100;

function useClassificationQuery(securityId: number) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "securities", securityId, "classification"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/securities/{security_id}/classification", {
          params: { ...forPortfolio(portfolioId).params, path: { security_id: securityId } },
        }),
      ),
  });
}

function useClassificationEdits(securityId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const params = { ...forPortfolio(portfolioId).params, path: { security_id: securityId } };
  // A tag moves Allocation, the stock share and Data's questions: refetch the portfolio's queries
  // (the allocation, this classification and the securities among them).
  const refresh = () => {
    void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
  };
  const save = useMutation({
    mutationFn: async (body: Manual) =>
      unwrap(await api.PUT("/api/securities/{security_id}/classification", { params, body })),
    onSuccess: refresh,
  });
  return { save };
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div style={{ display: "flex", flexWrap: "wrap", gap: "2px 10px", alignItems: "baseline" }}>
      <dt style={{ color: token("muted") }}>{label}</dt>
      <dd style={{ margin: 0 }}>{children}</dd>
    </div>
  );
}

function SourceText({
  source,
  effective,
  lookedThrough,
}: {
  source: Effective["class_source"];
  effective: Effective;
  lookedThrough: boolean;
}) {
  const { t } = useTranslation();
  return (
    <span style={{ color: token("muted") }}>
      {" · "}
      {t(`classification.sources.${source}`)}
      {lookedThrough && effective.as_of
        ? ` · ${t("classification.asOf", { date: formatDate(effective.as_of) })}`
        : ""}
      {lookedThrough && effective.estimated && (
        <span style={{ color: token("warn"), fontWeight: 600 }}>
          {" · "}
          {t("classification.estimated")}
        </span>
      )}
    </span>
  );
}

function Summary({ details }: { details: Details }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const nameOf = useSecurityName();
  const e = details.effective;
  // The API's `pct` is already percent points: worded as it is, never divided here.
  const classes = classText(e.classes, t, (c) => `${formatNumber(c.pct, language, 0)}%`);
  const managerName = e.manager.institution
    ? managerLabel({ key: `institution:${e.manager.institution}`, name: null }, t)
    : managerLabel(
        {
          key: e.manager.kind,
          name:
            e.manager.kind === "direct"
              ? nameOf(details.security_id, e.manager.name ?? "")
              : e.manager.name,
        },
        t,
      );
  return (
    <dl style={{ margin: 0, display: "flex", flexDirection: "column", gap: 8, fontSize: 14 }}>
      <Row label={t("classification.fieldClass")}>
        <b>{classes ?? t("classification.class.unclassified")}</b>
        {e.guaranteed && ` (${t("classification.guaranteed")})`}
        <SourceText
          source={e.class_source}
          effective={e}
          lookedThrough={e.class_source === "look_through"}
        />
      </Row>
      <Row label={t("classification.fieldRegion")}>
        <b>{t(`classification.region.${e.region}`)}</b>
        <SourceText source={e.region_source} effective={e} lookedThrough={false} />
      </Row>
      <Row label={t("classification.fieldStyle")}>
        <b>{t(`classification.style.${e.style}`)}</b>
        <SourceText source={e.style_source} effective={e} lookedThrough={false} />
      </Row>
      <Row label={t("classification.fieldManager")}>
        <b>{managerName}</b>
        <SourceText source={e.manager_source} effective={e} lookedThrough={false} />
      </Row>
    </dl>
  );
}

function TagForm({
  securityId,
  details,
  onDone,
}: {
  securityId: number;
  details: Details;
  onDone: () => void;
}) {
  const { t } = useTranslation();
  const { save } = useClassificationEdits(securityId);
  const m = details.manual;
  const [assetClass, setAssetClass] = useState<AssetClass | "">(m?.asset_class ?? "");
  const [region, setRegion] = useState<Region | "">(m?.region ?? "");
  const [style, setStyle] = useState<Style | "">(m?.style ?? "");
  const [guaranteed, setGuaranteed] = useState(m?.guaranteed ?? false);
  const [manager, setManager] = useState(m?.manager ?? "");
  const edited = () => {
    save.reset();
  };
  const body = (): Manual => ({
    asset_class: assetClass || null,
    region: region || null,
    style: style || null,
    guaranteed: assetClass === "bonds" && guaranteed,
    manager: manager.trim() === "" ? null : manager.trim(),
  });
  const start: Manual = {
    asset_class: m?.asset_class ?? null,
    region: m?.region ?? null,
    style: m?.style ?? null,
    guaranteed: m?.guaranteed ?? false,
    manager: m?.manager?.trim() ? m.manager.trim() : null,
  };
  const unchanged = JSON.stringify(body()) === JSON.stringify(start);
  const options = (values: readonly string[], key: string) => [
    { value: "", label: t("classification.default") },
    ...values.map((v) => ({ value: v, label: t(`classification.${key}.${v}`) })),
  ];
  return (
    <form
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        if (unchanged || save.isPending) return;
        save.mutate(body(), { onSuccess: onDone });
      }}
    >
      <Stack gap={10}>
        <Text fz={13} c={token("muted")}>
          {t("classification.formNote")}
        </Text>
        <NativeSelect
          label={t("classification.fieldClass")}
          value={assetClass}
          data={options(TAGGABLE_CLASSES, "class")}
          onChange={(e) => {
            const next = e.currentTarget.value as AssetClass | "";
            setAssetClass(next);
            if (next !== "bonds") setGuaranteed(false);
            edited();
          }}
        />
        {assetClass === "bonds" && (
          <Checkbox
            label={t("classification.guaranteed")}
            checked={guaranteed}
            onChange={(e) => {
              setGuaranteed(e.currentTarget.checked);
              edited();
            }}
          />
        )}
        <NativeSelect
          label={t("classification.fieldRegion")}
          value={region}
          data={options(
            REGIONS.filter((r) => r !== "unclassified"),
            "region",
          )}
          onChange={(e) => {
            setRegion(e.currentTarget.value as Region | "");
            edited();
          }}
        />
        <NativeSelect
          label={t("classification.fieldStyle")}
          value={style}
          data={options(
            STYLES.filter((s) => s !== "unclassified"),
            "style",
          )}
          onChange={(e) => {
            setStyle(e.currentTarget.value as Style | "");
            edited();
          }}
        />
        <TextInput
          label={t("classification.managerLabel")}
          description={t("classification.managerHint")}
          value={manager}
          maxLength={MANAGER_MAX}
          onChange={(e) => {
            setManager(e.currentTarget.value);
            edited();
          }}
        />
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <ActionButton
            primary
            type="submit"
            loading={save.isPending}
            disabled={unchanged || save.isPending}
          >
            {t("classification.save")}
          </ActionButton>
          {m !== null && (
            <ActionButton
              loading={save.isPending}
              onClick={() => {
                save.mutate(
                  {
                    asset_class: null,
                    region: null,
                    style: null,
                    guaranteed: false,
                    manager: null,
                  },
                  { onSuccess: onDone },
                );
              }}
            >
              {t("classification.clear")}
            </ActionButton>
          )}
          <ActionButton onClick={onDone}>{t("security.cancel")}</ActionButton>
        </Box>
        {save.error && (
          <Note tone="loss" role="alert">
            {t(`classification.errors.${errorCode(save.error)}`, {
              defaultValue: t(`data.errors.${errorCode(save.error)}`, {
                defaultValue: t("data.errors.unknown"),
              }),
            })}
          </Note>
        )}
      </Stack>
    </form>
  );
}

/** A security's classification with its sources; a manager can tag or clear it by hand. */
export function ClassificationSection({ securityId }: { securityId: number }) {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin(); // shared data: only the administrator edits it
  const query = useClassificationQuery(securityId);
  const [editing, setEditing] = useState(false);
  const [saved, setSaved] = useState(false);

  let body: ReactNode;
  if (query.isPending) body = <CardSkeleton lines={3} />;
  else if (query.isError) body = <ErrorState retry={() => void query.refetch()} />;
  else {
    const d = query.data;
    body = (
      <Stack gap={12}>
        <Summary details={d} />
        {canManage && notAdmin && <AdminOnlyEdits />}
        {canManage &&
          !notAdmin &&
          (editing ? (
            <TagForm
              key={d.manual ? "manual" : "none"}
              securityId={securityId}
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
                {d.manual ? t("classification.edit") : t("classification.enter")}
              </ActionButton>
              <div role="status">
                {saved && <Note tone="gain">{t("classification.saved")}</Note>}
              </div>
            </>
          ))}
      </Stack>
    );
  }
  return (
    <Stack gap={10} data-fb="classification-section">
      <CardTitle>{t("classification.title")}</CardTitle>
      {body}
    </Stack>
  );
}
