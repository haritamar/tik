import { Box, Skeleton, Stack, Table, Text, UnstyledButton, VisuallyHidden } from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { Fragment, type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { formatDate, formatMonth } from "../../lib/format";
import { useCurrencyQuestions } from "../../portfolio/useCurrencyQuestions";
import { useSecurityQuestions } from "../../portfolio/useSecurityQuestions";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import {
  type FetchSource,
  type Job,
  useAccounts,
  useAccountsHealth,
  useFetchReport,
  usePortfolioScope,
  useStagedPreviews,
} from "./dataApi";
import { exportPlan, localToday } from "./exportPlan";
import {
  type Freshness,
  type FreshnessRow,
  freshnessRows,
  questionLinkOf,
  reasonsOf,
} from "./freshnessRows";
import { distinctNotes, NoteText, useNoteValues } from "./Notice";
import { actionQuestionId, currencyQuestionId, securityQuestionId } from "./Questions";
import {
  ActionButton,
  errorCode,
  FetchFailure,
  Note,
  Panel,
  revealImport,
  SectionTitle,
} from "./ui";

const NEEDS_ATTENTION: ReadonlySet<Freshness> = new Set(["held", "stale", "empty", "fail"]);

function StatusBadge({ row }: { row: FreshnessRow }) {
  const { t } = useTranslation();
  const attention = NEEDS_ATTENTION.has(row.status);
  // "ok" here is complete and not behind its expected report: up to date.
  const key = row.status === "ok" ? "upToDate" : row.status;
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
        fontSize: 13,
        fontWeight: 600,
        padding: "4px 10px",
        borderRadius: 999,
        background: token(attention ? "warn-soft" : row.status === "ok" ? "gain-soft" : "soft"),
        color: token(attention ? "warn" : row.status === "ok" ? "gain" : "text"),
        whiteSpace: "nowrap",
      }}
    >
      <span aria-hidden="true">{attention ? "!" : row.status === "ok" ? "✓" : "·"}</span>
      {t(`data.freshness.status.${key}`)}
    </span>
  );
}

/** One short line under the badge: why the account isn't up to date, and how many more. */
function ReasonLine({ row }: { row: FreshnessRow }) {
  const { t, i18n } = useTranslation();
  const [first, ...more] = reasonsOf(row);
  const values = useNoteValues(first?.params ?? {});
  if (!first) return null;
  const key = `data.freshness.reason.${first.code}`;
  const count = typeof first.params.count === "number" ? first.params.count : undefined;
  const short = i18n.exists(key, count === undefined ? {} : { count });
  return (
    <Text fz={13} c={token(NEEDS_ATTENTION.has(row.status) ? "warn" : "muted")} lh={1.4}>
      {short ? <span>{t(key, values)}</span> : first.note ? <NoteText note={first.note} /> : null}
      {more.length > 0 && <> · {t("data.freshness.reason.more", { count: more.length })}</>}
    </Text>
  );
}

/** The status badge with the reason under it. */
function StatusCell({ row }: { row: FreshnessRow }) {
  return (
    <Stack gap={4} align="flex-start">
      <StatusBadge row={row} />
      <ReasonLine row={row} />
    </Stack>
  );
}

function ExportSteps({ row }: { row: FreshnessRow }) {
  const { t } = useTranslation();
  if (row.status === "closed") return null;
  const institution = row.account.institution;
  const plan = exportPlan(institution, row.asOf, localToday(), row.cadence.cadence);
  const name = t(`data.institutions.${institution}`);
  const transactions = (range: string) =>
    plan.yearly
      ? t(`data.export.${institution}.yearly`, { range })
      : t(`data.export.${institution}.transactions`, { range });
  const steps: string[] = [];
  if (plan.fetched) {
    steps.push(t(`data.export.${institution}.fetch`));
  }
  if (!plan.fetched && plan.files.length === 0) {
    steps.push(transactions(t("data.export.allHistory")));
  }
  for (const file of plan.files) {
    const range = t("data.export.range", { from: formatDate(file.from), to: formatDate(file.to) });
    steps.push(transactions(range));
  }
  if (plan.quietHint) steps.push(t(`data.export.${institution}.quiet`));
  if (plan.holdings) steps.push(t(`data.export.${institution}.holdings`));
  steps.push(t("data.export.addAbove"));
  // tik's own notes (a warning and a failure can say the same thing); the gaps are listed above.
  const notes = distinctNotes(row.health.messages).filter((m) => m.code !== "transactions_missing");
  return (
    <Box
      style={{
        background: token("warn-soft"),
        borderRadius: 14,
        padding: "14px 16px",
        fontSize: 14,
        lineHeight: 1.55,
      }}
    >
      <Stack gap={8}>
        <Text fw={600} fz={14} c={token("text")}>
          {plan.fetched
            ? t("data.export.titleFetched", { institution: name })
            : t("data.export.title", { institution: name })}
        </Text>
        <ol style={{ margin: 0, paddingInlineStart: 20, color: token("text") }}>
          {steps.map((step) => (
            <li key={step}>{step}</li>
          ))}
        </ol>
        {row.health.missing.map((gap) => (
          <Text key={gap.start} fz={14} c={token("warn")}>
            {t("data.freshness.missing", { from: formatDate(gap.start), to: formatDate(gap.end) })}
          </Text>
        ))}
        {notes.length > 0 && (
          <Stack gap={2}>
            <Text fz={13} fw={600} c={token("muted")}>
              {t("data.freshness.notes")}
            </Text>
            {notes.map((note) => (
              <Text key={`${note.code}:${JSON.stringify(note.params)}`} fz={13} c={token("muted")}>
                <NoteText note={note} />
              </Text>
            ))}
          </Stack>
        )}
      </Stack>
    </Box>
  );
}

function NextStep({
  row,
  heldLink,
  open,
  onToggle,
}: {
  row: FreshnessRow;
  /** The question card that covers this account's problem, if one does. */
  heldLink: string | null;
  open: boolean;
  onToggle: () => void;
}) {
  const { t } = useTranslation();
  if (row.status === "closed") return null; // nothing to export: no report is expected
  const warn = row.status === "stale" || row.status === "empty" || row.status === "fail";
  const button = (
    <UnstyledButton
      onClick={onToggle}
      aria-expanded={open}
      style={{
        minHeight: 44,
        padding: "0 14px",
        borderRadius: 12,
        background: token(warn ? "warn-soft" : "soft"),
        color: token(warn ? "warn" : "text"),
        fontWeight: 600,
        fontSize: 14,
      }}
    >
      {open ? t("data.freshness.hideSteps") : t("data.freshness.whatToExport")}
    </UnstyledButton>
  );
  if (heldLink) {
    return (
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        <a
          href={`#${heldLink}`}
          onClick={(e) => {
            // Hash routes: move focus to the card instead of changing the route.
            e.preventDefault();
            const card = document.getElementById(heldLink);
            card?.scrollIntoView({ behavior: "smooth", block: "center" });
            card?.focus();
          }}
          style={{
            display: "inline-flex",
            alignItems: "center",
            minHeight: 44,
            padding: "0 14px",
            borderRadius: 12,
            background: token("warn-soft"),
            color: token("warn"),
            fontWeight: 600,
            fontSize: 14,
            textDecoration: "none",
          }}
        >
          {t("data.freshness.toQuestion")}
        </a>
        {button}
      </Box>
    );
  }
  return button;
}

/** "Fetch now" for an account whose source has an API: fetch, then show the preview of a report
 * that waits for approval (one that only adds rows is saved already). */
function FetchNow({ row }: { row: FreshnessRow }) {
  const { t } = useTranslation();
  const institution = row.account.institution as FetchSource;
  const fetch = useFetchReport(institution, (job: Job) => {
    if (job.status === "succeeded" && job.import_id !== null && !job.saved)
      revealImport(job.import_id);
  });
  const job = fetch.job;
  const failed = fetch.finished && job?.status === "failed";
  let message: string | null = null;
  if (fetch.finished && job?.status === "succeeded") {
    if (job.saved) message = t("data.fetch.saved");
    else message = job.import_id === null ? t("data.fetch.nothingNew") : t("data.fetch.done");
  }
  return (
    <Stack gap={6} align="flex-start">
      <ActionButton
        loading={fetch.running}
        onClick={fetch.start}
        aria-label={t("data.fetch.label", { account: row.account.display_name })}
      >
        {fetch.running ? t("data.fetch.running") : t("data.fetch.button")}
      </ActionButton>
      {message && (
        <Note tone="gain" role="status">
          {message}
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

/** What an account's row offers: fetch now (API sources, for a manager) and the export steps. */
function RowActions({
  row,
  heldLink,
  open,
  onToggle,
}: {
  row: FreshnessRow;
  heldLink: string | null;
  open: boolean;
  onToggle: () => void;
}) {
  const { canManage } = usePortfolioScope();
  return (
    <Stack gap={8} align="flex-start">
      {row.account.fetchable && canManage && <FetchNow row={row} />}
      <NextStep row={row} heldLink={heldLink} open={open} onToggle={onToggle} />
    </Stack>
  );
}

function useHeldLinks(): Map<number, string> {
  const staged = useStagedPreviews();
  const links = new Map<number, string>();
  for (const imp of staged.imports) {
    const first = imp.preview?.unknown_actions[0];
    if (first && imp.account_id !== null && !links.has(imp.account_id)) {
      links.set(imp.account_id, actionQuestionId(imp.id));
    }
  }
  return links;
}

export function FreshnessSection() {
  const { t } = useTranslation();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const accounts = useAccounts();
  const health = useAccountsHealth();
  const heldLinks = useHeldLinks();
  const unknown = useCurrencyQuestions().questions ?? [];
  const facts = useSecurityQuestions().questions ?? [];
  const currencies = new Map([
    ...unknown.map((q) => [q.security_id, currencyQuestionId(q.security_id)] as const),
    ...facts
      .filter((q) => q.field === "currency")
      .map((q) => [q.security_id, securityQuestionId(q.id)] as const),
  ]);
  const linkOf = (row: FreshnessRow) =>
    questionLinkOf(row, heldLinks.get(row.account.id) ?? null, currencies);
  const [open, setOpen] = useState<Record<number, boolean>>({});

  const rows = freshnessRows(accounts.data ?? [], health.data ?? []);
  const toggle = (id: number) => () => {
    setOpen((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  let content: ReactNode;
  if (accounts.isLoading || health.isLoading) {
    content = (
      <Stack gap={8} px={12}>
        <Skeleton h={48} />
        <Skeleton h={48} />
        <Skeleton h={48} />
      </Stack>
    );
  } else if (accounts.isError || health.isError) {
    content = (
      <Box px={12}>
        <Note tone="loss" role="alert">
          {t("data.freshness.loadError")}
        </Note>
      </Box>
    );
  } else if (rows.length === 0) {
    content = (
      <Text px={12} fz={15} c={token("muted")}>
        {t("data.freshness.empty")}
      </Text>
    );
  } else if (phone) {
    content = (
      <ul
        style={{
          listStyle: "none",
          margin: 0,
          padding: "0 8px",
          display: "flex",
          flexDirection: "column",
          gap: 10,
        }}
      >
        {rows.map((row) => {
          const attention = NEEDS_ATTENTION.has(row.status);
          const id = row.account.id;
          return (
            <li
              key={id}
              style={{
                border: `1px solid ${token(attention ? "warn" : "line")}`,
                borderRadius: 16,
                padding: 14,
                display: "flex",
                flexDirection: "column",
                gap: 10,
              }}
            >
              <Box style={{ display: "flex", justifyContent: "space-between", gap: 10 }}>
                <AccountName row={row} />
                <StatusCell row={row} />
              </Box>
              <dl
                style={{
                  margin: 0,
                  display: "grid",
                  gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                  gap: "8px 12px",
                  fontSize: 14,
                }}
              >
                <Fact label={t("data.freshness.asOf")}>
                  <DateCell value={row.asOf} />
                </Fact>
                <Fact label={t("data.freshness.since")}>
                  <DateCell value={row.since} />
                </Fact>
                <Fact label={t("data.freshness.expected")} wide>
                  <CadenceCell row={row} />
                </Fact>
              </dl>
              <RowActions
                row={row}
                heldLink={linkOf(row)}
                open={!!open[id]}
                onToggle={toggle(id)}
              />
              {open[id] && <ExportSteps row={row} />}
            </li>
          );
        })}
      </ul>
    );
  } else {
    content = (
      <Table verticalSpacing={12} horizontalSpacing={14} fz={15}>
        <Table.Thead>
          <Table.Tr c={token("muted")} fz={13}>
            <Table.Th fw={500}>{t("data.freshness.account")}</Table.Th>
            <Table.Th fw={500}>{t("data.freshness.asOf")}</Table.Th>
            <Table.Th fw={500}>{t("data.freshness.since")}</Table.Th>
            <Table.Th fw={500}>{t("data.freshness.expected")}</Table.Th>
            <Table.Th fw={500}>{t("data.freshness.statusTitle")}</Table.Th>
            <Table.Th fw={500}>{t("data.freshness.next")}</Table.Th>
          </Table.Tr>
        </Table.Thead>
        <Table.Tbody>
          {rows.map((row) => {
            const id = row.account.id;
            return (
              <Fragment key={id}>
                <Table.Tr>
                  <Table.Th scope="row" fw={500}>
                    <AccountName row={row} />
                  </Table.Th>
                  <Table.Td>
                    <DateCell value={row.asOf} />
                  </Table.Td>
                  <Table.Td c={token("muted")}>
                    <DateCell value={row.since} />
                  </Table.Td>
                  <Table.Td>
                    <CadenceCell row={row} />
                  </Table.Td>
                  <Table.Td>
                    <StatusCell row={row} />
                  </Table.Td>
                  <Table.Td>
                    <RowActions
                      row={row}
                      heldLink={linkOf(row)}
                      open={!!open[id]}
                      onToggle={toggle(id)}
                    />
                  </Table.Td>
                </Table.Tr>
                {open[id] && (
                  <Table.Tr>
                    <Table.Td colSpan={6}>
                      <ExportSteps row={row} />
                    </Table.Td>
                  </Table.Tr>
                )}
              </Fragment>
            );
          })}
        </Table.Tbody>
      </Table>
    );
  }

  return (
    <Panel fb="freshness-table" labelledBy="acc-title" padding="20px 8px 12px">
      <Box px={12}>
        <SectionTitle
          id="acc-title"
          title={t("data.freshness.title")}
          note={t("data.freshness.note")}
        />
      </Box>
      {content}
    </Panel>
  );
}

function AccountName({ row }: { row: FreshnessRow }) {
  const { t } = useTranslation();
  return (
    <Stack gap={2} style={{ minWidth: 0 }}>
      <Text component="span" fw={600}>
        {row.account.display_name}
      </Text>
      <Text component="span" fz={13} c={token("muted")} fw={400}>
        {t(`data.kinds.${row.account.account_kind}`)} ·{" "}
        {row.fetched ? t("data.freshness.fetched") : t("data.freshness.file")}
      </Text>
      {row.health.estimate && (
        <Text component="span" fz={13} c={token("warn")} fw={400}>
          {t("data.freshness.estimatedTo", {
            month: formatMonth(row.health.estimate.to),
            track: row.health.estimate.track_name ?? String(row.health.estimate.track_id),
          })}
        </Text>
      )}
    </Stack>
  );
}

function DateCell({ value }: { value: string | null }) {
  const { t } = useTranslation();
  return value ? (
    <bdi>{formatDate(value)}</bdi>
  ) : (
    <>
      <span aria-hidden="true">—</span>
      <VisuallyHidden>{t("data.freshness.noData")}</VisuallyHidden>
    </>
  );
}

function CadenceCell({ row }: { row: FreshnessRow }) {
  const { t } = useTranslation();
  const c = row.cadence;
  // A yearly report can be due more than a year ahead: its date says the year.
  const short = c.cadence !== "yearly";
  return (
    <Stack gap={2}>
      <span>
        {t(`data.cadence.${c.cadence}`)}
        {!c.isDefault && (
          <Text component="span" fz={13} c={token("muted")}>
            {" "}
            {t("data.cadence.setByYou")}
          </Text>
        )}
      </span>
      {c.closed && (
        <Text component="span" fz={13} c={token("muted")}>
          {t("data.cadence.closed")}
        </Text>
      )}
      {c.dueBy && (
        <Text component="span" fz={13} c={token(c.stale ? "warn" : "muted")}>
          {c.stale
            ? t("data.cadence.wasDue", { date: formatDate(c.dueBy, { short }) })
            : t("data.cadence.nextBy", { date: formatDate(c.dueBy, { short }) })}
        </Text>
      )}
    </Stack>
  );
}

function Fact({ label, children, wide }: { label: string; children: ReactNode; wide?: boolean }) {
  return (
    <div
      style={{
        display: "flex",
        flexDirection: "column",
        gap: 2,
        ...(wide ? { gridColumn: "1 / -1" } : {}),
      }}
    >
      <dt style={{ fontSize: 12, color: token("muted") }}>{label}</dt>
      <dd style={{ margin: 0 }}>{children}</dd>
    </div>
  );
}
