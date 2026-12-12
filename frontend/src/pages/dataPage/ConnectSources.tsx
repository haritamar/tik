import { Stack } from "@mantine/core";
import { useTranslation } from "react-i18next";

import {
  type FetchSource,
  type Job,
  useFetchReport,
  useFetchSources,
  usePortfolioScope,
  useStagedImports,
} from "./dataApi";
import { ActionButton, errorCode, FetchFailure, Note, revealImport } from "./ui";

/** "Connect Kraken": the first fetch of a source, started from the app; it stages like an upload. */
function Connect({ source }: { source: FetchSource }) {
  const { t } = useTranslation();
  const fetch = useFetchReport(source, (job: Job) => {
    if (job.status === "succeeded" && job.import_id !== null) revealImport(job.import_id);
  });
  const job = fetch.job;
  const name = t(`data.institutions.${source}`);
  const failed = fetch.finished && job?.status === "failed";
  return (
    <Stack gap={6} align="flex-start">
      <ActionButton loading={fetch.running} onClick={fetch.start}>
        {fetch.running ? t("data.fetch.running") : t("data.connect.button", { source: name })}
      </ActionButton>
      {fetch.finished && job?.status === "succeeded" && (
        <Note tone="gain" role="status">
          {job.import_id === null ? t("data.fetch.nothingNew") : t("data.fetch.done")}
        </Note>
      )}
      {fetch.startError !== null && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(fetch.startError)}`, {
            defaultValue: t("data.errors.unknown"),
          })}
        </Note>
      )}
      {failed && (
        <Note tone="loss" role="alert">
          <FetchFailure code={job.error_code} names={job.error_names} message={job.error} />
        </Note>
      )}
    </Stack>
  );
}

/**
 * Connect buttons for the sources the server is set up for and this portfolio hasn't fetched
 * yet. A source that isn't set up shows nothing; a viewer sees nothing at all.
 */
export function ConnectSources() {
  const { canManage } = usePortfolioScope();
  const sources = useFetchSources();
  const staged = useStagedImports();
  if (!canManage) return null;
  // A file of the source already waiting for confirmation: fetching again would stage a copy.
  const waiting = new Set((staged.data ?? []).map((imp) => imp.institution));
  const open = (sources.data ?? []).filter(
    (s) => s.connectable && s.account_id === null && !waiting.has(s.source),
  );
  if (open.length === 0) return null;
  return (
    <Stack gap={10} align="flex-start">
      {open.map((s) => (
        <Connect key={s.source} source={s.source} />
      ))}
    </Stack>
  );
}
