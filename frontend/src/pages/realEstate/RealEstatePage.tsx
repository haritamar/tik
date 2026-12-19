import { Box, Group, Stack, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { NameList } from "../../analytics/ValueNotice";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, EmptyState, ErrorState } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton } from "../dataPage/ui";
import { PageTitle, PortfolioGate } from "../Page";
import { PropertyCard } from "./PropertyCard";
import { PropertyForm } from "./PropertyForm";
import { useProperties, usePropertyFigures } from "./realEstateApi";
import { ValuesDialog } from "./ValuesDialog";

type Dialog = { kind: "add" } | { kind: "edit" | "values"; id: number } | null;

function RealEstateContent() {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const { canManage } = usePortfolioScope();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const properties = useProperties();
  const figures = usePropertyFigures();
  const [dialog, setDialog] = useState<Dialog>(null);
  const close = () => {
    setDialog(null);
  };

  if (properties.isPending || figures.isPending)
    return (
      <Card fb="loading">
        <CardSkeleton lines={5} />
      </Card>
    );
  if (properties.isError || figures.isError)
    return (
      <ErrorState
        retry={() => {
          void properties.refetch();
          void figures.refetch();
        }}
      />
    );
  const all = properties.data;
  const figuresOf = new Map(figures.data.properties.map((f) => [f.account_id, f]));
  const chosen =
    dialog && dialog.kind !== "add" ? all.find((p) => p.account_id === dialog.id) : undefined;
  const leftOut = all.filter((p) => figures.data.left_out.includes(p.account_id));
  const add = canManage && (
    <Box>
      <ActionButton
        primary
        onClick={() => {
          setDialog({ kind: "add" });
        }}
      >
        {t("realEstate.add")}
      </ActionButton>
    </Box>
  );
  return (
    <Stack gap={20}>
      {all.length === 0 ? (
        <Card fb="empty">
          <EmptyState>{t(canManage ? "realEstate.empty" : "realEstate.viewerEmpty")}</EmptyState>
          {add}
        </Card>
      ) : (
        <>
          <Group gap={16} align="flex-end" justify="space-between">
            <Card fb="kpi" component="div" style={{ flex: "0 1 420px", gap: 4 }}>
              <Text fz={14} c={token("muted")}>
                {t("realEstate.value")}
              </Text>
              <Text fz={28} fw={700}>
                <Isolated>
                  {leftOut.length === all.length
                    ? "—"
                    : formatMoney(figures.data.value, "ILS", language)}
                </Isolated>
              </Text>
              <Text fz={13} c={token("muted")}>
                {t("realEstate.valueNote", { count: all.length - leftOut.length })}{" "}
                {all.some((p) => p.has_mortgage) && t("realEstate.mortgageNotIn")}
              </Text>
              {leftOut.length > 0 && (
                <Text fz={13} c={token("warn")}>
                  <Trans
                    t={t}
                    i18nKey="realEstate.leftOut"
                    components={{
                      names: (
                        <NameList
                          items={leftOut.map((p) => ({ key: p.account_id, name: p.name }))}
                        />
                      ),
                    }}
                  />
                </Text>
              )}
            </Card>
            {add}
          </Group>
          {all.map((p, i) => (
            <PropertyCard
              key={p.account_id}
              property={p}
              figures={figuresOf.get(p.account_id)}
              canManage={canManage}
              short={phone && i > 0}
              onEdit={() => {
                setDialog({ kind: "edit", id: p.account_id });
              }}
              onValue={() => {
                setDialog({ kind: "values", id: p.account_id });
              }}
            />
          ))}
        </>
      )}
      {dialog?.kind === "add" && <PropertyForm onClose={close} />}
      {dialog?.kind === "edit" && chosen && (
        <PropertyForm
          property={chosen}
          figures={figuresOf.get(chosen.account_id)}
          onClose={close}
        />
      )}
      {dialog?.kind === "values" && chosen && <ValuesDialog property={chosen} onClose={close} />}
    </Stack>
  );
}

export function RealEstatePage() {
  const { t } = useTranslation();
  const portfolioId = usePortfolio().current?.id ?? null;
  return (
    <Stack gap={20} data-fb="real-estate">
      <PageTitle>{t("nav.realEstate")}</PageTitle>
      <PortfolioGate>
        <RealEstateContent key={String(portfolioId)} />
      </PortfolioGate>
    </Stack>
  );
}
