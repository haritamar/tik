import { Box, Group, Stack, Text } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { NameList } from "../../analytics/ValueNotice";
import { AssistantHint } from "../../connector/AssistantHint";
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
import {
  isSome,
  owesOn,
  type Property,
  type PropertyValue,
  useProperties,
  usePropertyFigures,
} from "./realEstateApi";
import { SalesDialog } from "./SalesDialog";
import { TrialDialog } from "./TrialDialog";
import { ValuesDialog } from "./ValuesDialog";

type Dialog =
  | { kind: "add" }
  | { kind: "edit" | "values" | "trial"; id: number }
  | { kind: "sales"; id: number; value: PropertyValue | null }
  | null;

function Tile({ label, value, children }: { label: string; value: string; children: ReactNode }) {
  return (
    <Card fb="kpi" component="div" style={{ flex: "1 1 260px", maxWidth: 420, gap: 4 }}>
      <Text fz={14} c={token("muted")}>
        {label}
      </Text>
      <Text fz={28} fw={700}>
        <Isolated>{value}</Isolated>
      </Text>
      {children}
    </Card>
  );
}

function TileNote({ children }: { children: ReactNode }) {
  return (
    <Text fz={13} c={token("muted")}>
      {children}
    </Text>
  );
}

/** A sentence that names the properties a figure is without. */
function Names({
  i18nKey,
  of,
}: {
  i18nKey: "realEstate.leftOut" | "realEstate.noStatement" | "realEstate.owedUnknown";
  of: Property[];
}) {
  const { t } = useTranslation();
  return (
    <Text fz={13} c={token("warn")}>
      <Trans
        t={t}
        i18nKey={i18nKey}
        components={{
          names: <NameList items={of.map((p) => ({ key: p.account_id, name: p.name }))} />,
        }}
      />
    </Text>
  );
}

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
  // Said to have a mortgage with no statement in, so it counts in full; and one whose balance isn't
  // known yet, so it is in neither the mortgages nor the equity.
  const noStatement = all.filter((p) => p.estimate?.before_mortgage);
  const owedUnknown = all.filter((p) => p.estimate?.owed === null);
  const sellerOwed = all.some((p) => p.estimate && isSome(p.estimate.owed_to_seller));
  const mortgaged =
    all.some(owesOn) || sellerOwed || noStatement.length > 0 || owedUnknown.length > 0;
  const total = (amount: string, none: boolean) =>
    none ? "—" : formatMoney(amount, "ILS", language);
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
        <>
          <Card fb="empty">
            <EmptyState>{t(canManage ? "realEstate.empty" : "realEstate.viewerEmpty")}</EmptyState>
            {add}
          </Card>
          <AssistantHint page="realEstate" />
        </>
      ) : (
        <>
          <Group gap={16} align="flex-end" justify="space-between">
            <Group gap={16} align="stretch" style={{ flex: "1 1 320px" }}>
              <Tile
                label={t("realEstate.value")}
                value={total(figures.data.value, leftOut.length === all.length)}
              >
                <TileNote>
                  {t("realEstate.valueNote", { count: all.length - leftOut.length })}
                </TileNote>
                {leftOut.length > 0 && <Names i18nKey="realEstate.leftOut" of={leftOut} />}
              </Tile>
              {mortgaged && (
                <>
                  <Tile
                    label={t(sellerOwed ? "realEstate.owedTotal" : "realEstate.mortgages")}
                    value={total(figures.data.owed, !all.some(owesOn) && !sellerOwed)}
                  >
                    <TileNote>
                      {t(sellerOwed ? "realEstate.owedTotalNote" : "realEstate.mortgagesNote")}
                    </TileNote>
                    {noStatement.length > 0 && (
                      <Names i18nKey="realEstate.noStatement" of={noStatement} />
                    )}
                    {owedUnknown.length > 0 && (
                      <Names i18nKey="realEstate.owedUnknown" of={owedUnknown} />
                    )}
                  </Tile>
                  <Tile
                    label={t("realEstate.equity")}
                    value={total(
                      figures.data.equity,
                      !figures.data.properties.some((f) => f.equity_ils !== null),
                    )}
                  >
                    <TileNote>{t("realEstate.equityNote")}</TileNote>
                  </Tile>
                </>
              )}
            </Group>
            {add}
          </Group>
          <AssistantHint page="realEstate" />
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
              onSales={() => {
                setDialog({ kind: "sales", id: p.account_id, value: null });
              }}
              onTry={() => {
                setDialog({ kind: "trial", id: p.account_id });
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
      {dialog?.kind === "values" && chosen && (
        <ValuesDialog
          property={chosen}
          onSales={(value) => {
            setDialog({ kind: "sales", id: chosen.account_id, value });
          }}
          onClose={close}
        />
      )}
      {dialog?.kind === "trial" && chosen && (
        <TrialDialog property={chosen} today={figures.data.end} onClose={close} />
      )}
      {dialog?.kind === "sales" && chosen && (
        <SalesDialog
          property={chosen}
          value={dialog.value}
          onEdit={() => {
            setDialog({ kind: "edit", id: chosen.account_id });
          }}
          onClose={close}
        />
      )}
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
