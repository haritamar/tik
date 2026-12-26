import {
  Box,
  Checkbox,
  NativeSelect,
  Stack,
  Text,
  TextInput,
  UnstyledButton,
  VisuallyHidden,
} from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatNumber } from "../../lib/format";
import { token } from "../../theme/theme";
import { AddedPreview } from "./AddedBatch";
import { MortgagePreview } from "./AddedMortgage";
import { SalesPreview } from "./AddedSales";
import { ValuesPreview } from "./AddedValues";
import {
  type Account,
  type AccountKind,
  type Import,
  useAccounts,
  useCommitImport,
  useDiscardImport,
  useImport,
  useUpdateImport,
} from "./dataApi";
import { FileRows } from "./FileRows";
import {
  importFlow,
  namedRows,
  type Need,
  outsidePeriod,
  type Standing,
  standing,
  startingPeriod,
  type Step,
} from "./importFlow";
import { type NoteData, NoteText } from "./Notice";
import { FileSuggestion } from "./Proposals";
import { actionQuestionId, isolate } from "./Questions";
import { SentBy } from "./SentFiles";
import {
  ActionButton,
  cardPartId,
  errorCode,
  ErrorNote,
  importCardId,
  JumpLink,
  jumpTarget,
  Note,
} from "./ui";

// One staged file, step by step (Import pipeline): its source, account, period or holdings
// date, unknown actions, the preview, removals, then Confirm or Cancel. Everything shown is
// the API's answer, so a file left half-way resumes where it stopped.

/** The kinds a Spark account can be: its files don't say. */
export const SPARK_KINDS: readonly AccountKind[] = [
  "gemel",
  "gemel_lehashkaa",
  "hishtalmut",
  "brokerage",
];

function Buttons({ children }: { children: ReactNode }) {
  return <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>{children}</Box>;
}

function AccountStep({ imp, accounts }: { imp: Import; accounts: Map<number, Account> }) {
  const { t } = useTranslation();
  const update = useUpdateImport(imp.id);
  const q = imp.preview?.account_question ?? null;
  const [mode, setMode] = useState<"answer" | "choose" | "create">(
    q?.decision === "choose" ? "choose" : q?.decision === "create" || !q ? "create" : "answer",
  );
  const [chosen, setChosen] = useState<string>("");
  const [name, setName] = useState(q?.default_name ?? "");
  const [kind, setKind] = useState<AccountKind | "">("");
  const needsKind = q?.needs_kind ?? false;
  const label = (id: number, fallback: string) => accounts.get(id)?.display_name ?? fallback;
  // A mortgage file belongs to a property that is already added: a file can't make one.
  const property = q !== null && !q.may_create;
  const word = (key: string) => t(`data.import.${key}${property ? "Property" : "Account"}`);

  if (mode === "answer" && q?.suggested_account_id != null) {
    const suggested = q.suggested_account_id;
    return (
      <Stack gap={8}>
        <Text fz={15}>
          {t("data.import.isItFrom", { account: label(suggested, String(suggested)) })}
        </Text>
        <Buttons>
          <ActionButton
            primary
            loading={update.isPending}
            onClick={() => {
              update.mutate({ account_id: suggested });
            }}
          >
            {word("yesThis")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              setMode("choose");
            }}
          >
            {word("another")}
          </ActionButton>
        </Buttons>
        <ErrorNote error={update.error} />
      </Stack>
    );
  }
  if (mode === "choose" && q && q.candidates.length > 0) {
    return (
      <Stack gap={8}>
        <NativeSelect
          label={t(q.may_create ? "data.import.whichAccount" : "data.import.whichProperty")}
          value={chosen}
          onChange={(e) => {
            setChosen(e.currentTarget.value);
          }}
          data={[
            { value: "", label: word("choose") },
            ...q.candidates.map((c) => ({
              value: String(c.account_id),
              label: label(c.account_id, c.label),
            })),
            ...(q.may_create ? [{ value: "new", label: t("data.import.newAccount") }] : []),
          ]}
          size="md"
        />
        {q.number != null && (
          <Text fz={14} c={token("muted")}>
            {t("data.import.takesNumber", { number: isolate(q.number) })}
          </Text>
        )}
        <Buttons>
          <ActionButton
            primary
            disabled={chosen === ""}
            loading={update.isPending}
            onClick={() => {
              if (chosen === "new") setMode("create");
              else update.mutate({ account_id: Number(chosen) });
            }}
          >
            {word("use")}
          </ActionButton>
        </Buttons>
        <ErrorNote error={update.error} />
      </Stack>
    );
  }
  if (property)
    return (
      <Stack gap={8}>
        <Text fz={15}>{t("data.import.addPropertyFirst")}</Text>
        {q.candidates.length > 0 && (
          <Buttons>
            <ActionButton
              onClick={() => {
                setMode("choose");
              }}
            >
              {word("another")}
            </ActionButton>
          </Buttons>
        )}
      </Stack>
    );
  return (
    <Stack gap={8}>
      <Text fz={14} c={token("muted")}>
        {t("data.import.createNote")}
      </Text>
      <TextInput
        label={t("data.import.accountName")}
        value={name}
        onChange={(e) => {
          setName(e.currentTarget.value);
        }}
        size="md"
      />
      {needsKind && (
        <NativeSelect
          label={t("data.import.accountKind")}
          value={kind}
          onChange={(e) => {
            setKind(e.currentTarget.value as AccountKind | "");
          }}
          data={[
            { value: "", label: t("data.import.chooseKind") },
            ...SPARK_KINDS.map((k) => ({ value: k, label: t(`data.kinds.${k}`) })),
          ]}
          size="md"
        />
      )}
      <Buttons>
        <ActionButton
          primary
          disabled={needsKind && kind === ""}
          loading={update.isPending}
          onClick={() => {
            update.mutate({
              new_account: {
                display_name: name.trim() || null,
                account_kind: kind === "" ? null : kind,
              },
            });
          }}
        >
          {t("data.import.createAccount")}
        </ActionButton>
        {q && q.candidates.length > 0 && (
          <ActionButton
            onClick={() => {
              setMode("choose");
            }}
          >
            {t("data.import.anotherAccount")}
          </ActionButton>
        )}
      </Buttons>
      <ErrorNote error={update.error} />
    </Stack>
  );
}

// How tik chose the period it suggests; `null`: the server didn't say.
const SUGGESTED = {
  rows: "data.import.periodSuggested_rows",
  upload: "data.import.periodSuggested_upload",
  continues: "data.import.periodSuggested_continues",
} as const;

function DatesStep({ imp, reason }: { imp: Import; reason: Step["reason"] }) {
  const { t } = useTranslation();
  const update = useUpdateImport(imp.id);
  const holdings = imp.report_kind === "holdings";
  const starting = startingPeriod(imp);
  const [from, setFrom] = useState(starting.from);
  const [to, setTo] = useState(starting.to);
  const [asOf, setAsOf] = useState(imp.as_of ?? "");
  if (holdings) {
    return (
      <Stack gap={8}>
        <Text fz={14} c={token("muted")}>
          {reason === "confirm" ? t("data.import.asOfFromFile") : t("data.import.asOfMissing")}
        </Text>
        <TextInput
          type="date"
          label={t("data.import.asOf")}
          value={asOf}
          onChange={(e) => {
            setAsOf(e.currentTarget.value);
          }}
          size="md"
          maw={260}
        />
        <Buttons>
          <ActionButton
            primary
            disabled={asOf === ""}
            loading={update.isPending}
            onClick={() => {
              update.mutate({ as_of: asOf });
            }}
          >
            {t("data.import.confirmDate")}
          </ActionButton>
        </Buttons>
        <ErrorNote error={update.error} />
      </Stack>
    );
  }
  return (
    <Stack gap={8}>
      <Text fz={14} c={token("muted")}>
        {reason === "widen"
          ? t(
              imp.period_source === "file"
                ? "data.import.periodWiden_file"
                : "data.import.periodWiden",
            )
          : reason !== "confirm"
            ? t("data.import.periodMissing")
            : t(
                imp.period_basis === null
                  ? "data.import.periodSuggested"
                  : SUGGESTED[imp.period_basis],
              )}
      </Text>
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 12 }}>
        <TextInput
          type="date"
          label={t("data.import.from")}
          value={from}
          onChange={(e) => {
            setFrom(e.currentTarget.value);
          }}
          size="md"
        />
        <TextInput
          type="date"
          label={t("data.import.to")}
          value={to}
          onChange={(e) => {
            setTo(e.currentTarget.value);
          }}
          size="md"
        />
      </Box>
      <Buttons>
        <ActionButton
          primary
          disabled={from === "" || to === "" || from > to}
          loading={update.isPending}
          onClick={() => {
            update.mutate({ period: { start: from, end: to } });
          }}
        >
          {t("data.import.confirmPeriod")}
        </ActionButton>
      </Buttons>
      <ErrorNote error={update.error} />
    </Stack>
  );
}

function Chip({ n, label, tone }: { n: number; label: string; tone: "accent" | "warn" | "soft" }) {
  const { language } = useLanguage();
  const colors = {
    accent: ["accent-soft", "accent-text"],
    warn: ["warn-soft", "warn"],
    soft: ["soft", "muted"],
  } as const;
  const [bg, fg] = colors[tone];
  return (
    <span
      style={{
        fontSize: 13,
        padding: "4px 10px",
        borderRadius: 999,
        background: token(bg),
        color: token(fg),
      }}
    >
      <bdi>{formatNumber(String(n), language)}</bdi> {label}
    </span>
  );
}

function PreviewStep({
  imp,
  conflicts,
  batch,
}: {
  imp: Import;
  conflicts: NoteData[];
  /** What an assistant prepared: its own preview (the rows, what is asked, the totals). Of a
   * manual file, its rows that look like ones that were added. */
  batch?: ReactNode;
}) {
  const { t } = useTranslation();
  const preview = imp.preview;
  if (!preview) return null;
  const d = preview.diff;
  return (
    <Stack gap={8}>
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        {imp.report_kind === "holdings" ? (
          <>
            <Chip n={preview.holdings_new} label={t("data.import.holdings")} tone="accent" />
            {preview.holdings_replaced > 0 && (
              <Chip
                n={preview.holdings_replaced}
                label={t("data.import.holdingsReplaced")}
                tone="warn"
              />
            )}
          </>
        ) : (
          d && (
            <>
              <Chip n={d.added} label={t("data.import.added")} tone="accent" />
              {d.changed > 0 && <Chip n={d.changed} label={t("data.import.changed")} tone="warn" />}
              {d.refreshed > 0 && (
                <Chip n={d.refreshed} label={t("data.import.refreshed")} tone="warn" />
              )}
              {(preview.added == null || d.unchanged > 0) && (
                <Chip n={d.unchanged} label={t("data.import.unchanged")} tone="soft" />
              )}
              {preview.added == null && (
                <Chip
                  n={d.removed}
                  label={t("data.import.removed")}
                  tone={d.removed ? "warn" : "soft"}
                />
              )}
            </>
          )
        )}
      </Box>
      {preview.estimated_rows.length > 0 && (
        <Note tone="warn">
          {t("data.import.estimated", { count: preview.estimated_rows.length })}
        </Note>
      )}
      {preview.warnings.map((w) => (
        <Note key={`${w.code}:${JSON.stringify(w.params)}`} tone="warn">
          <span aria-hidden="true">! </span>
          <NoteText note={w} />
        </Note>
      ))}
      {conflicts.map((c, i) => (
        <Box
          key={`${c.code}:${JSON.stringify(c.params)}`}
          {...jumpTarget(cardPartId(imp.id, `conflict-${String(i)}`))}
          role="group"
          aria-labelledby={cardPartId(imp.id, `conflict-${String(i)}`)} // named by its own words
        >
          <Note tone="warn">
            <span aria-hidden="true">! </span>
            <NoteText note={c} />
          </Note>
        </Box>
      ))}
      {batch}
    </Stack>
  );
}

/** Where one thing that stops the card from being saved is settled, the best place first. A
 * conflict: the part that asks, or the first row it names, or else where the card says it (a
 * file's rows aren't listed). Of `several`, the conflicts are said beside each other. */
function needTargets(imp: Import, need: Need, several: boolean): [string, ...string[]] {
  if (need.kind === "step") {
    const step = cardPartId(imp.id, `step-${need.step.id}`);
    return need.step.id === "actions" ? [actionQuestionId(imp.id), step] : [step];
  }
  const own = cardPartId(imp.id, `conflict-${String(need.index)}`);
  if (several) return [own];
  if (need.note.code === "added_totals_differ") return [cardPartId(imp.id, "totals"), own];
  if (need.note.code === "sales_unanswered") return [cardPartId(imp.id, "asks"), own];
  const [row] = namedRows(need.note);
  return row === undefined ? [own] : [cardPartId(imp.id, `row-${String(row)}`), own];
}

/** Beside a disabled "Confirm and save": the one thing that stops it, or how many do, with a link
 * to it (to the first). The card can be many screens long, and what stops it is above the rows. */
function StillNeeded({ imp, needs }: { imp: Import; needs: Need[] }) {
  const { t } = useTranslation();
  const [first] = needs;
  if (!first) return null;
  const several = needs.length > 1;
  const stepWords = ({ id }: Step) => {
    if (id === "account")
      return t(
        imp.preview?.account_question?.may_create === false
          ? "data.import.needed.property"
          : "data.import.needed.account",
      );
    if (id === "dates")
      return t(
        imp.report_kind === "holdings" ? "data.import.needed.asOf" : "data.import.needed.period",
      );
    return t(id === "actions" ? "data.import.needed.actions" : "data.import.needed.removals");
  };
  return (
    <Text
      component="div"
      fz={13}
      c={token("muted")}
      role="group"
      aria-label={t("data.import.needed.label")}
    >
      {several ? (
        t("data.import.needed.several", { count: needs.length })
      ) : first.kind === "step" ? (
        stepWords(first.step)
      ) : (
        <NoteText note={first.note} />
      )}{" "}
      <JumpLink
        to={needTargets(imp, first, several)}
        block={first.kind === "step" && first.step.id === "actions" ? "center" : "start"}
      >
        {t(several ? "data.import.needed.toFirst" : "data.import.needed.to")}
      </JumpLink>
    </Text>
  );
}

function StepRow({
  importId,
  step,
  title,
  children,
}: {
  importId: number;
  step: Step;
  title: string;
  children?: ReactNode;
}) {
  const target = jumpTarget(cardPartId(importId, `step-${step.id}`));
  const { t } = useTranslation();
  const mark = step.state === "done" ? "✓" : step.state === "ask" ? "!" : "·";
  const color = step.state === "done" ? "gain" : step.state === "ask" ? "warn" : "muted";
  return (
    <li
      {...target}
      aria-current={step.state === "ask" ? "step" : undefined}
      style={{ ...target.style, display: "flex", gap: 10, alignItems: "flex-start" }}
    >
      <span
        aria-hidden="true"
        style={{
          flex: "none",
          width: 24,
          height: 24,
          borderRadius: 999,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          fontSize: 13,
          fontWeight: 700,
          background: token(
            step.state === "done" ? "gain-soft" : step.state === "ask" ? "warn-soft" : "soft",
          ),
          color: token(color),
        }}
      >
        {mark}
      </span>
      <Stack gap={6} style={{ flex: 1, minWidth: 0 }}>
        <Text fz={14} fw={600}>
          {title}
          <VisuallyHidden> ({t(`data.import.state.${step.state}`)})</VisuallyHidden>
        </Text>
        {children}
      </Stack>
    </li>
  );
}

const STANDING_TONE = {
  ready: "gain",
  ask: "warn",
  replaces: "warn",
  blocked: "loss",
  saving: "gain",
} as const;

function Pill({ tone, children }: { tone: "gain" | "warn" | "loss"; children: ReactNode }) {
  return (
    <Text
      component="span"
      fz={13}
      fw={600}
      style={{
        color: token(tone),
        background: token(`${tone}-soft`),
        padding: "2px 10px",
        borderRadius: 999,
      }}
    >
      {children}
    </Text>
  );
}

/** One file's line in a long list: what it is and how it stands; pressing it opens its steps. */
/** What a card is called: a file's name, or the document the assistant read for what it prepared. */
function CardTitle({ imp }: { imp: Import }) {
  const { t } = useTranslation();
  const added =
    imp.preview?.added ?? imp.preview?.values ?? imp.preview?.sales ?? imp.preview?.mortgage;
  if (!added) {
    const name = (
      <bdi dir="ltr" style={{ fontWeight: 600, fontSize: 15, overflowWrap: "anywhere" }}>
        {imp.file_name}
      </bdi>
    );
    if (!imp.sent_by) return name;
    return (
      <span style={{ minWidth: 0, display: "inline-flex", flexDirection: "column" }}>
        {name}
        <SentBy assistant={imp.sent_by.assistant} />
      </span>
    );
  }
  return (
    <span style={{ minWidth: 0, display: "inline-flex", flexDirection: "column" }}>
      <bdi dir="auto" style={{ fontWeight: 600, fontSize: 15, overflowWrap: "anywhere" }}>
        {added.source}
      </bdi>
      <span style={{ fontSize: 13, color: token("muted"), overflowWrap: "anywhere" }}>
        {added.assistant === null ? (
          t("data.added.preparedByAnon")
        ) : (
          <bdi dir="auto">{t("data.added.preparedBy", { assistant: added.assistant })}</bdi>
        )}
      </span>
    </span>
  );
}

function CardLine({
  imp,
  about,
  dates,
  state,
  open,
  onToggle,
}: {
  imp: Import;
  about: string;
  dates: string | null;
  state: Standing;
  open: boolean;
  onToggle: () => void;
}) {
  const { t } = useTranslation();
  const notes = (imp.preview?.warnings.length ?? 0) + (imp.preview?.estimated_rows.length ? 1 : 0);
  return (
    <UnstyledButton
      onClick={onToggle}
      onMouseDown={(e) => {
        // Safari gives a pressed button's focus to the card around it, which would open the card
        // just before the click closes it again: a press moves no focus.
        e.preventDefault();
      }}
      aria-expanded={open}
      mih={44}
      style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "4px 12px" }}
    >
      <span aria-hidden="true">{open ? "▴" : "▾"}</span>
      <CardTitle imp={imp} />
      <Text component="span" fz={14} c={token("muted")}>
        {about}
        {dates && (
          <>
            {" · "}
            <bdi>{dates}</bdi>
          </>
        )}
      </Text>
      <Pill tone={STANDING_TONE[state]}>
        {state === "ask" ? t("data.import.held") : t(`data.import.line.${state}`)}
      </Pill>
      {notes > 0 && (
        <Text component="span" fz={13} c={token("warn")}>
          {t("data.import.line.notes", { count: notes })}
        </Text>
      )}
    </UnstyledButton>
  );
}

/**
 * What a batch of prepared rows shows of the steps: its source and actions are the rows' own, and
 * it has days only when it says it is the whole record of some (it is never asked for any).
 */
function shownForBatch(step: Step, imp: Import): boolean {
  if (step.id === "source" || step.id === "actions") return false;
  if (step.id === "dates") return imp.period_from !== null && imp.period_to !== null;
  return true;
}

/** What a card holds: a file or an assistant's rows, or a property's values, similar sales or a
 * mortgage's document. */
export type Prepared = "rows" | "values" | "sales" | "mortgage";

export function ImportCard({
  imp: listed,
  canManage,
  compact = false,
  busy = false,
  onCommitted,
}: {
  /** The file from the page's one list (its stored preview included). */
  imp: Import;
  canManage: boolean;
  /** One of many: a line that opens (also when something takes the focus to the card). */
  compact?: boolean;
  /** Files are being saved together: this one waits. */
  busy?: boolean;
  /** `source`: the document of what an assistant prepared (it has no file to name). */
  onCommitted: (imp: Import, source: string | null, what: Prepared) => void;
}) {
  const { t } = useTranslation();
  const importId = listed.id;
  const isSales = listed.preview?.sales != null;
  const isBatch = listed.preview?.added != null || isSales;
  const [opened, setOpened] = useState(false);
  const open = !compact || opened;
  // Rows an assistant prepared come with their rows from the import's own request only, made
  // with the rights of whoever opens it (the list leaves them out). So does the estimate of similar
  // sales, which is of the day it is looked at.
  const single = useImport(importId, isBatch && open && listed.status === "staged");
  const whole = single.data?.preview;
  const imp =
    isBatch && single.data && (whole?.added != null || whole?.sales != null) ? single.data : listed;
  const added = imp.preview?.added ?? null;
  // Or a property's values it prepared, which come whole with the list.
  const values = imp.preview?.values ?? null;
  const sales = imp.preview?.sales ?? null;
  const mortgage = imp.preview?.mortgage ?? null;
  const prepared = added ?? values ?? sales ?? mortgage;
  const what: Prepared =
    sales !== null ? "sales" : values !== null ? "values" : mortgage !== null ? "mortgage" : "rows";
  const own = (
    {
      sales: "addedSales",
      values: "addedValues",
      mortgage: "addedMortgage",
      rows: added ? "added" : "import",
    } as const
  )[what]; // its words
  const accounts = useAccounts();
  const commit = useCommitImport(importId);
  const discard = useDiscardImport(importId);
  // The counts the portfolio agreed to remove: a new preview with other counts asks again.
  const [removalsFor, setRemovalsFor] = useState<string | null>(null);
  const [discarding, setDiscarding] = useState(false);

  if (imp.status !== "staged") return null;
  const d = imp.preview?.diff;
  const removalCounts = d
    ? `${String(d.removed)}/${String(d.changed)}/${String(d.existing_in_window)}`
    : "";
  const removalsOk = removalsFor === removalCounts;
  const flow = importFlow(imp, removalsOk);
  const byId = new Map((accounts.data ?? []).map((a) => [a.id, a]));
  const institution = imp.institution ? t(`data.institutions.${imp.institution}`) : "";
  const kind = imp.report_kind ? t(`data.import.kind.${imp.report_kind}`) : "";
  const step = (id: Step["id"]) => flow.steps.find((s) => s.id === id);
  const account = imp.account_id === null ? undefined : byId.get(imp.account_id);
  const unknown = imp.preview?.unknown_actions ?? [];
  const firstUnknown = unknown[0];
  const outside = outsidePeriod(imp);
  const dates =
    prepared !== null
      ? null
      : imp.report_kind === "holdings"
        ? imp.as_of && formatDate(imp.as_of)
        : imp.period_from &&
          imp.period_to &&
          `${formatDate(imp.period_from)}–${formatDate(imp.period_to)}`;

  /** What an assistant suggests for a step of a file; what one prepared asks nothing of these. */
  const suggested = (asks: "account" | "period" | "date" | "row_dates") =>
    prepared === null && <FileSuggestion importId={imp.id} asks={asks} accounts={byId} />;
  const content: Record<Step["id"], ReactNode> = {
    source: (
      <Text fz={14} c={token("muted")}>
        {institution} · {kind}
      </Text>
    ),
    account:
      step("account")?.state === "done" ? (
        <Text fz={14} c={token("muted")}>
          {account?.display_name}
        </Text>
      ) : canManage ? (
        <>
          {suggested("account")}
          <AccountStep imp={imp} accounts={byId} />
        </>
      ) : null,
    dates:
      step("dates")?.state === "done" ? (
        <Text fz={14} c={token("muted")}>
          {(added ?? mortgage) !== null && imp.period_from !== null && imp.period_to !== null ? (
            <bdi>{`${formatDate(imp.period_from)}–${formatDate(imp.period_to)}`}</bdi>
          ) : (
            <bdi>{dates}</bdi>
          )}
        </Text>
      ) : (
        <>
          {outside && (
            <Note tone="warn">
              <span aria-hidden="true">! </span>
              <NoteText note={outside} />
            </Note>
          )}
          {suggested(imp.report_kind === "holdings" ? "date" : "period")}
          {canManage && (
            <DatesStep
              key={`${imp.period_from ?? ""}${imp.period_to ?? ""}${imp.as_of ?? ""}`}
              imp={imp}
              reason={step("dates")?.reason}
            />
          )}
        </>
      ),
    actions:
      unknown.length === 0 ? (
        <Text fz={14} c={token("muted")}>
          {t("data.import.actionsKnown")}
        </Text>
      ) : (
        <Text fz={14}>
          {t("data.import.actionsHeld", { count: unknown.length })}{" "}
          {firstUnknown && (
            <JumpLink to={[actionQuestionId(imp.id)]} block="center">
              {t("data.freshness.toQuestion")}
            </JumpLink>
          )}
        </Text>
      ),
    preview: (
      <>
        {(imp.preview?.estimated_rows.length ?? 0) > 0 && suggested("row_dates")}
        {step("preview")?.state === "done" ? (
          <PreviewStep
            imp={imp}
            conflicts={flow.conflicts}
            batch={
              added !== null ? (
                <AddedPreview
                  imp={imp}
                  added={added}
                  canManage={canManage}
                  loading={single.isPending}
                  failed={single.isError}
                />
              ) : values !== null ? (
                <ValuesPreview
                  importId={imp.id}
                  batch={values}
                  currency={account?.base_currency ?? "ILS"}
                  canManage={canManage}
                />
              ) : sales !== null ? (
                <SalesPreview
                  importId={imp.id}
                  batch={sales}
                  name={account?.display_name ?? ""}
                  canManage={canManage}
                />
              ) : mortgage !== null ? (
                <MortgagePreview document={mortgage} />
              ) : (
                (imp.preview?.file_rows.length ?? 0) > 0 && (
                  <FileRows imp={imp} rows={imp.preview?.file_rows ?? []} canManage={canManage} />
                )
              )
            }
          />
        ) : (
          <Text fz={14} c={token("muted")}>
            {t("data.import.previewWaits")}
          </Text>
        )}
      </>
    ),
    removals: imp.preview?.diff && (
      <Checkbox
        checked={removalsOk}
        disabled={!canManage || step("preview")?.state !== "done"}
        onChange={(e) => {
          setRemovalsFor(e.currentTarget.checked ? removalCounts : null);
        }}
        label={t("data.import.confirmRemovals", {
          count: imp.preview.diff.removed + imp.preview.diff.changed,
          existing: imp.preview.diff.existing_in_window,
        })}
        color="orange"
      />
    ),
  };

  return (
    <Box
      component="article"
      data-fb="import-card"
      id={importCardId(importId)}
      tabIndex={-1}
      aria-label={prepared?.source ?? imp.file_name}
      onFocus={(e) => {
        if (e.target === e.currentTarget) setOpened(true);
      }}
      style={{
        background: token("soft"),
        borderRadius: 14,
        padding: open ? 14 : "0 14px",
        scrollMarginTop: 88,
      }}
    >
      <Stack gap={12}>
        {compact ? (
          <CardLine
            imp={imp}
            about={[account?.display_name ?? institution, what === "rows" && kind]
              .filter(Boolean)
              .join(" · ")}
            dates={dates}
            state={standing(imp)}
            open={open}
            onToggle={() => {
              setOpened((o) => !o);
            }}
          />
        ) : (
          <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "6px 12px" }}>
            <CardTitle imp={imp} />
            {imp.in_run ? (
              <Pill tone="gain">{t("data.import.line.saving")}</Pill>
            ) : (
              flow.held && <Pill tone="warn">{t("data.import.held")}</Pill>
            )}
          </Box>
        )}
        {open && (
          // A file waiting in a run is only read: the server saves it next.
          <fieldset
            disabled={imp.in_run}
            style={{
              border: 0,
              margin: 0,
              padding: 0,
              minWidth: 0,
              display: "flex",
              flexDirection: "column",
              gap: 12,
            }}
          >
            <ol
              style={{
                margin: 0,
                padding: 0,
                listStyle: "none",
                display: "flex",
                flexDirection: "column",
                gap: 12,
              }}
            >
              {flow.steps
                .filter((s) => prepared === null || shownForBatch(s, imp))
                .map((s) => (
                  <StepRow
                    key={s.id}
                    importId={imp.id}
                    step={s}
                    title={t(
                      s.id === "dates"
                        ? imp.report_kind === "holdings"
                          ? "data.import.step.asOf"
                          : "data.import.step.period"
                        : `data.import.step.${s.id}`,
                    )}
                  >
                    {content[s.id]}
                  </StepRow>
                ))}
            </ol>
            {canManage &&
              (discarding ? (
                <Stack gap={8}>
                  <Note tone="warn">{t(`data.${own}.discardNote`)}</Note>
                  <Buttons>
                    <ActionButton
                      color="red"
                      primary
                      loading={discard.isPending}
                      onClick={() => {
                        discard.mutate();
                      }}
                    >
                      {t(`data.${own}.discard`)}
                    </ActionButton>
                    <ActionButton
                      onClick={() => {
                        setDiscarding(false);
                      }}
                    >
                      {t("data.import.keep")}
                    </ActionButton>
                  </Buttons>
                  <ErrorNote error={discard.error} />
                </Stack>
              ) : (
                <Stack gap={8}>
                  <Buttons>
                    <ActionButton
                      primary
                      disabled={!flow.canCommit || busy || imp.in_run}
                      loading={commit.isPending}
                      onClick={() => {
                        commit.mutate(
                          {
                            confirmRemovals: flow.needsRemovals && removalsOk,
                            seen: imp.preview?.token ?? null,
                          },
                          {
                            onSuccess: (done) => {
                              onCommitted(done, prepared?.source ?? null, what);
                            },
                          },
                        );
                      }}
                    >
                      {t("data.import.confirm")}
                    </ActionButton>
                    <ActionButton
                      onClick={() => {
                        setDiscarding(true);
                      }}
                    >
                      {t("data.import.cancel")}
                    </ActionButton>
                  </Buttons>
                  <StillNeeded imp={imp} needs={flow.needs} />
                  <ErrorNote error={commit.error} />
                  {errorCode(commit.error) === "replaced_since_staged" && (
                    <Buttons>
                      <ActionButton
                        onClick={() => {
                          setDiscarding(true);
                        }}
                      >
                        {t("data.import.discardReplaced")}
                      </ActionButton>
                    </Buttons>
                  )}
                </Stack>
              ))}
          </fieldset>
        )}
      </Stack>
    </Box>
  );
}
