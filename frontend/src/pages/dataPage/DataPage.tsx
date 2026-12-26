import { Alert, Button, Loader, Stack, Text } from "@mantine/core";
import { Fragment } from "react";
import { useTranslation } from "react-i18next";

import { AssistantHint } from "../../connector/AssistantHint";
import { NewPortfolioForm } from "../../portfolio/NewPortfolio";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import { PageTitle } from "../Page";
import { AddedBatchesSection } from "./AddedBatches";
import { AddReports } from "./AddReports";
import { useAccounts, useAccountsHealth, usePortfolioScope } from "./dataApi";
import { FreshnessSection } from "./Freshness";
import { freshnessRows } from "./freshnessRows";
import { FundFeesSection } from "./FundFees";
import { MarketDataSection } from "./MarketData";
import { MissingDataSection } from "./MissingData";
import { MortgageNoticesSection } from "./MortgageNotices";
import { PriceSuggestionsSection } from "./PriceSuggestions";
import { QuestionsSection } from "./Questions";
import { RebuildNotesSection } from "./RebuildNotes";
import { SavedPriceFilesSection } from "./SavedPriceFiles";
import { TrackFilesSection } from "./TrackFiles";
import { Note, Panel, SectionTitle } from "./ui";

// Data: questions for the portfolio first, then adding reports, then how fresh each account is
// (User interface: Data; Staying up to date). Replaces Import, Data Health and "Update my data".

function Summary() {
  const { t } = useTranslation();
  const accounts = useAccounts();
  const health = useAccountsHealth();
  if (!accounts.data || !health.data) return null;
  const rows = freshnessRows(accounts.data, health.data);
  if (rows.length === 0) return null;
  const fine = rows.filter((r) => r.status === "ok").length;
  return (
    <Text fz={15} c={token("muted")}>
      {t("data.summary", { fine, total: rows.length })}
    </Text>
  );
}

/** No portfolio yet: name one, then add its reports. */
function CreatePortfolio() {
  const { t } = useTranslation();
  return (
    <Panel labelledBy="new-portfolio" fb="new-portfolio">
      <SectionTitle
        id="new-portfolio"
        title={t("data.newPortfolio.title")}
        note={t("data.newPortfolio.note")}
      />
      <NewPortfolioForm />
    </Panel>
  );
}

export function DataPage() {
  const { t } = useTranslation();
  const { current, isLoading, isError, retry } = usePortfolio();
  const { canManage } = usePortfolioScope();

  let body;
  if (isLoading) body = <Loader aria-label={t("app.loading")} />;
  else if (isError)
    body = (
      <Alert color="red" title={t("errors.load")}>
        <Button variant="light" color="red" onClick={retry}>
          {t("errors.retry")}
        </Button>
      </Alert>
    );
  else if (!current) body = <CreatePortfolio />;
  else
    // Keyed by the portfolio: answers and saved files shown in the page never carry over to
    // another portfolio.
    body = (
      <Fragment key={current.id}>
        <QuestionsSection />
        <MissingDataSection />
        <FundFeesSection />
        <TrackFilesSection />
        <PriceSuggestionsSection />
        <SavedPriceFilesSection />
        <MortgageNoticesSection />
        {canManage && <RebuildNotesSection />}
        {canManage ? (
          <AddReports />
        ) : (
          <Note tone="soft">{t(current.is_demo ? "demo.readOnly" : "data.viewerNote")}</Note>
        )}
        <AssistantHint page="data" />
        <AddedBatchesSection />
        <FreshnessSection />
        <MarketDataSection />
      </Fragment>
    );

  return (
    <Stack gap={20} data-fb="data">
      <Stack gap={4}>
        <PageTitle>{t("nav.data")}</PageTitle>
        {current && <Summary />}
      </Stack>
      {body}
    </Stack>
  );
}
