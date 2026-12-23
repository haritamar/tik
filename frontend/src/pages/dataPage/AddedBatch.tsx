import { Box, Skeleton, Stack, Text, UnstyledButton } from "@mantine/core";
import { Fragment, type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatPrice, formatUnits } from "../../lib/format";
import { token } from "../../theme/theme";
import {
  type AddedBatch,
  type AddedRow,
  type Alike,
  type Import,
  type StatedTotal,
  useAnswerAdded,
} from "./dataApi";
import { isolate } from "./Questions";
import { ActionButton, ErrorNote, Note } from "./ui";

// The preview of rows an assistant prepared (docs/plan/21-connector-for-ai-assistants.md,
// "Staging rows"): each row beside the words it was read from, what is asked about it (a likely
// duplicate, a field that couldn't be read), and the totals the document states. Every text the
// assistant sent is untrusted: it is shown as plain text, isolated from the direction around it,
// and long words break.

/** With more rows than this, the ones that need nothing are folded (the others always show). */
export const FOLDED_ROWS = 50;

const NUMBER = /^-?\d+(\.\d+)?$/;

/** Plain text of the assistant's, isolated from the text around it, breaking long words. */
export function Said({ children, block = false }: { children: ReactNode; block?: boolean }) {
  return (
    <bdi
      dir="auto"
      style={{
        overflowWrap: "anywhere",
        ...(block ? { display: "block", whiteSpace: "pre-wrap" } : {}),
      }}
    >
      {children}
    </bdi>
  );
}

function useFigures() {
  const { language } = useLanguage();
  return {
    money: (value: string, currency: string | null) =>
      NUMBER.test(value) && currency
        ? formatMoney(value, currency, language, { amount: "single" })
        : value,
    units: (value: string) => (NUMBER.test(value) ? formatUnits(value, language) : value),
    price: (value: string, currency: string | null) =>
      NUMBER.test(value) && currency ? formatPrice(value, currency, language) : value,
    plainNumber: (value: string) => (NUMBER.test(value) ? formatUnits(value, language) : value),
  };
}

/** An action in words. A property's are named by what they are: its withdrawal is what the manager
 * paid out. */
function useActionWord(ofProperty: boolean) {
  const { t } = useTranslation();
  return (action: string | null): string =>
    action === null
      ? "—"
      : t(ofProperty ? `data.propertyItems.${action}` : `data.added.action.${action}`, {
          defaultValue: action,
        });
}

const PILL = {
  warn: ["warn-soft", "warn"],
  gain: ["gain-soft", "gain"],
  soft: ["card", "muted"],
} as const;

export function Pill({ tone, children }: { tone: keyof typeof PILL; children: ReactNode }) {
  const [bg, fg] = PILL[tone];
  return (
    <Text
      component="span"
      fz={13}
      fw={600}
      style={{
        color: token(fg),
        background: token(bg),
        padding: "2px 10px",
        borderRadius: 999,
      }}
    >
      {children}
    </Text>
  );
}

/** The words of the document that a row was read from. */
export function FromDocument({ text }: { text: string }) {
  const { t } = useTranslation();
  return (
    <Box
      component="blockquote"
      m={0}
      style={{
        borderInlineStart: `3px solid ${token("line")}`,
        paddingInlineStart: 10,
        fontSize: 14,
        color: token("muted"),
      }}
    >
      <Text component="span" fz={12} c={token("muted")} display="block">
        {t("data.added.fromDocument")}
      </Text>
      <Said block>{text}</Said>
    </Box>
  );
}

/** One labelled figure of a row: a field that couldn't be read is marked in words and an icon. */
export function Figure({
  label,
  value,
  unclear,
}: {
  label: string;
  value: ReactNode;
  unclear: boolean;
}) {
  const { t } = useTranslation();
  const empty = value === null || value === "";
  return (
    <Box style={{ minWidth: 0 }}>
      <Text component="dt" fz={12} c={token("muted")}>
        {label}
      </Text>
      <Text component="dd" fz={15} m={0} style={{ overflowWrap: "anywhere" }}>
        {empty ? "—" : value}
        {unclear && (
          <Text component="span" fz={13} fw={600} c={token("warn")} display="block">
            <span aria-hidden="true">? </span>
            {t("data.added.notReadMark")}
          </Text>
        )}
      </Text>
    </Box>
  );
}

function RowFigures({ row, ofProperty }: { row: AddedRow; ofProperty: boolean }) {
  const { t } = useTranslation();
  const f = useFigures();
  const action = useActionWord(ofProperty);
  const unclear = new Set<string>(row.unclear);
  const f2 = (key: string) => t(`data.added.fields.${key}`);
  const currency = row.currency;
  return (
    <Box
      component="dl"
      m={0}
      style={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fit, minmax(130px, 1fr))",
        gap: 8,
      }}
    >
      <Figure
        label={f2("day")}
        value={row.day === null ? null : <bdi>{formatDate(row.day)}</bdi>}
        unclear={unclear.has("date")}
      />
      <Figure label={f2("action")} value={action(row.action)} unclear={unclear.has("action")} />
      {(row.security !== null ||
        row.name !== null ||
        unclear.has("security") ||
        unclear.has("name")) && (
        <Figure
          label={f2("security")}
          value={
            row.security === null && row.name === null ? null : (
              <>
                {row.name !== null && <Said>{row.name}</Said>}
                {row.name !== null && row.security !== null && " "}
                {row.security !== null && (
                  <bdi dir="ltr" style={{ color: token("muted") }}>
                    {row.security}
                  </bdi>
                )}
              </>
            )
          }
          unclear={unclear.has("security") || unclear.has("name")}
        />
      )}
      {(row.quantity !== null || unclear.has("quantity")) && (
        <Figure
          label={f2("quantity")}
          value={row.quantity === null ? null : <bdi>{f.units(row.quantity)}</bdi>}
          unclear={unclear.has("quantity")}
        />
      )}
      {(row.price !== null || unclear.has("price")) && (
        <Figure
          label={f2("price")}
          value={row.price === null ? null : <bdi>{f.price(row.price, currency)}</bdi>}
          unclear={unclear.has("price")}
        />
      )}
      <Figure
        label={f2("amount")}
        value={row.amount === null ? null : <bdi>{f.money(row.amount, currency)}</bdi>}
        unclear={unclear.has("amount")}
      />
      {(unclear.has("currency") || (row.currency === null && row.amount !== null)) && (
        <Figure
          label={f2("currency")}
          value={row.currency === null ? null : <bdi>{row.currency}</bdi>}
          unclear={unclear.has("currency")}
        />
      )}
      {(row.fee !== null || unclear.has("fee")) && (
        <Figure
          label={f2("fee")}
          value={row.fee === null ? null : <bdi>{f.money(row.fee, currency)}</bdi>}
          unclear={unclear.has("fee")}
        />
      )}
      {(row.tax !== null || unclear.has("tax")) && (
        <Figure
          label={f2("tax")}
          value={row.tax === null ? null : <bdi>{f.money(row.tax, currency)}</bdi>}
          unclear={unclear.has("tax")}
        />
      )}
      {(row.through !== null || unclear.has("through")) && (
        <Figure
          label={f2("through")}
          value={
            row.through === null
              ? null
              : t(`data.added.through.${row.through}`, { defaultValue: row.through })
          }
          unclear={unclear.has("through")}
        />
      )}
      {(row.note !== null || unclear.has("note")) && (
        <Figure
          label={f2("note")}
          value={row.note === null ? null : <Said>{row.note}</Said>}
          unclear={unclear.has("note")}
        />
      )}
    </Box>
  );
}

/** A movement tik has (or another row waits with) in one short line. */
function movementLine(a: Alike, words: ReturnType<typeof useMovementWords>): ReactNode {
  return (
    <>
      <bdi>{formatDate(a.day)}</bdi>
      {" · "}
      {words.type(a)}
      {a.security !== null && (
        <>
          {" · "}
          <Said>{a.security}</Said>
        </>
      )}
      {a.quantity !== null && (
        <>
          {" · "}
          <bdi dir="ltr">{words.units(a.quantity)}</bdi>
        </>
      )}
      {" · "}
      <bdi>{words.money(a.amount, a.currency)}</bdi>
    </>
  );
}

function useMovementWords() {
  const { t } = useTranslation();
  const f = useFigures();
  return {
    type: (a: Alike) =>
      a.property_item !== null
        ? t(`data.propertyItems.${a.property_item}`, { defaultValue: a.property_item })
        : t(`data.types.${a.type}`, { defaultValue: a.raw_action }),
    money: (v: string, c: string) => f.money(v, c),
    units: f.units,
  };
}

function Side({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Box
      style={{
        flex: "1 1 220px",
        minWidth: 0,
        background: token("card"),
        borderRadius: 10,
        padding: "8px 10px",
        fontSize: 14,
        overflowWrap: "anywhere",
      }}
    >
      <Text fz={12} c={token("muted")}>
        {title}
      </Text>
      {children}
    </Box>
  );
}

/** One likely duplicate: the row and the movement beside each other, and the question. */
function AlikeQuestion({
  row,
  ofProperty,
  other,
  canManage,
  answering,
  onAnswer,
}: {
  row: AddedRow;
  ofProperty: boolean;
  other: Alike;
  canManage: boolean;
  answering: boolean;
  onAnswer: (answer: "same" | "different") => void;
}) {
  const { t } = useTranslation();
  const words = useMovementWords();
  const f = useFigures();
  const action = useActionWord(ofProperty);
  const mine = (
    <>
      {row.day !== null && <bdi>{formatDate(row.day)}</bdi>}
      {" · "}
      {action(row.action)}
      {row.security !== null && (
        <>
          {" · "}
          <Said>{row.security}</Said>
        </>
      )}
      {row.quantity !== null && (
        <>
          {" · "}
          <bdi dir="ltr">
            {f.units(row.quantity)}
            {row.price !== null && ` × ${f.price(row.price, row.currency)}`}
          </bdi>
        </>
      )}
      {row.amount !== null && (
        <>
          {" · "}
          <bdi>{f.money(row.amount, row.currency)}</bdi>
        </>
      )}
    </>
  );
  return (
    <Stack gap={8} role="group" aria-label={t("data.added.alikeNote", { number: row.number })}>
      <Text fz={14} fw={600}>
        {t("data.added.alikeTitle")}
      </Text>
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        <Side title={t("data.added.thisRow")}>
          <Text fz={14}>{mine}</Text>
        </Side>
        <Side title={t("data.added.otherMovement")}>
          <Text fz={14}>{movementLine(other, words)}</Text>
          <Text fz={13} c={token("muted")}>
            {other.where === "same_batch" ? (
              t("data.added.whereSameBatch", { number: other.number ?? 0 })
            ) : (
              <>
                {t(other.where === "saved" ? "data.added.whereSaved" : "data.added.whereWaiting")}
                {": "}
                <Said>{other.source}</Said>
                {other.where === "waiting" &&
                  other.number !== null &&
                  `, ${t("data.added.row", { number: other.number })}`}
              </>
            )}
          </Text>
        </Side>
      </Box>
      <Text fz={13} c={token("muted")}>
        {t("data.added.alikeNote", { number: row.number })}
      </Text>
      {canManage && (
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          <ActionButton
            disabled={answering}
            onClick={() => {
              onAnswer("different");
            }}
          >
            {t("data.added.noDifferent")}
          </ActionButton>
          <ActionButton
            disabled={answering}
            onClick={() => {
              onAnswer("same");
            }}
          >
            {t("data.added.yesSame")}
          </ActionButton>
        </Box>
      )}
    </Stack>
  );
}

function RowView({
  row,
  ofProperty,
  canManage,
  answering,
  send,
}: {
  row: AddedRow;
  /** Its rows are neither history nor corrections, as no report is of a property. */
  ofProperty: boolean;
  canManage: boolean;
  answering: boolean;
  send: (answers: { answer: "leave_out" | "reset" | "same" | "different"; other?: string }) => void;
}) {
  const { t } = useTranslation();
  const words = useMovementWords();
  const counts = row.counts_as;
  const out = row.left_out;
  const own = (answer: "leave_out" | "reset") => () => {
    send({ answer });
  };
  return (
    <li
      id={`added-row-${String(row.number)}`}
      aria-label={t("data.added.row", { number: row.number })}
      style={{
        background: token("soft"),
        borderRadius: 12,
        padding: "10px 12px",
        listStyle: "none",
        display: "flex",
        flexDirection: "column",
        gap: 8,
        border: `1px solid ${token(out ? "line" : "soft")}`,
      }}
    >
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "4px 10px" }}>
        <Text fw={700} fz={15}>
          {t("data.added.row", { number: row.number })}
        </Text>
        {out && <Pill tone="warn">{t("data.added.rowLeftOut")}</Pill>}
        {counts !== null && !out && !ofProperty && (
          <Pill tone="soft">
            {t(
              counts === "history" ? "data.added.countsAsHistory" : "data.added.countsAsCorrection",
            )}
          </Pill>
        )}
      </Box>
      <Box style={{ opacity: out ? 0.6 : 1 }}>
        <RowFigures row={row} ofProperty={ofProperty} />
      </Box>
      {row.source_text !== null && <FromDocument text={row.source_text} />}
      {row.same_as !== null && (
        <Stack gap={4}>
          <Text fz={14}>{t("data.added.sameAs", { source: isolate(row.same_as.source) })}</Text>
          <Text fz={13} c={token("muted")}>
            {movementLine(row.same_as, words)}
          </Text>
        </Stack>
      )}
      {row.same_gone && <Note tone="warn">{t("data.added.sameGone")}</Note>}
      {row.different.map((d) => (
        <Text key={d.key} fz={13} c={token("muted")}>
          {t("data.added.saidDifferent", { source: isolate(d.source), day: formatDate(d.day) })}
        </Text>
      ))}
      {!out &&
        row.alike.map((a) => (
          <AlikeQuestion
            key={a.key}
            row={row}
            ofProperty={ofProperty}
            other={a}
            canManage={canManage}
            answering={answering}
            onAnswer={(answer) => {
              send({ answer, other: a.key });
            }}
          />
        ))}
      {canManage && (
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
          {row.same_gone ? (
            <>
              <ActionButton
                disabled={answering}
                aria-label={t("data.added.keepRowLabel", { number: row.number })}
                onClick={own("reset")}
              >
                {t("data.added.keepRow")}
              </ActionButton>
              <ActionButton
                disabled={answering}
                aria-label={t("data.added.leaveOutLabel", { number: row.number })}
                onClick={own("leave_out")}
              >
                {t("data.added.leaveOut")}
              </ActionButton>
            </>
          ) : out ? (
            row.same_as !== null ? (
              <ActionButton disabled={answering} onClick={own("reset")}>
                {t("data.added.changeAnswer")}
              </ActionButton>
            ) : (
              <ActionButton
                disabled={answering}
                aria-label={t("data.added.keepRowLabel", { number: row.number })}
                onClick={own("reset")}
              >
                {t("data.added.keepRow")}
              </ActionButton>
            )
          ) : (
            <>
              <ActionButton
                disabled={answering}
                aria-label={t("data.added.leaveOutLabel", { number: row.number })}
                onClick={own("leave_out")}
              >
                {t("data.added.leaveOut")}
              </ActionButton>
              {row.different.length > 0 && (
                <ActionButton disabled={answering} onClick={own("reset")}>
                  {t("data.added.changeAnswer")}
                </ActionButton>
              )}
            </>
          )}
        </Box>
      )}
    </li>
  );
}

/** The totals that aren't of one action. */
const OF_CASH = new Set(["money_in", "money_out", "payout", "cash_start", "cash_end"]);

const needsAnswer = (r: AddedRow) =>
  !r.left_out && (r.alike.length > 0 || r.unclear.length > 0) ? true : r.same_gone;

function Totals({
  added,
  ofProperty,
  canManage,
  answering,
  onConfirm,
}: {
  added: AddedBatch;
  ofProperty: boolean;
  canManage: boolean;
  answering: boolean;
  onConfirm: (key: string) => void;
}) {
  const { t } = useTranslation();
  const f = useFigures();
  if (added.totals.length === 0) return null;
  const own = (w: string) => ofProperty && !OF_CASH.has(w);
  const what = (w: string) =>
    t(own(w) ? `data.propertyItems.${w}` : `data.added.what.${w}`, { defaultValue: w });
  const status = (x: StatedTotal) =>
    x.found === null
      ? { icon: "?", text: t("data.added.totalsUnchecked"), tone: "muted" as const }
      : x.differs
        ? { icon: "✗", text: t("data.added.totalsDiffer"), tone: "warn" as const }
        : { icon: "✓", text: t("data.added.totalsAgree"), tone: "gain" as const };
  return (
    <Stack gap={8}>
      <Text fz={14} fw={600}>
        {t("data.added.totalsTitle")}
      </Text>
      <table
        style={{
          width: "100%",
          tableLayout: "fixed",
          borderCollapse: "collapse",
          fontSize: 13,
        }}
      >
        <thead>
          <tr style={{ textAlign: "start", color: token("muted") }}>
            <th
              scope="col"
              style={{ textAlign: "start", fontWeight: 500, padding: "4px 4px 4px 0" }}
            >
              {t("data.added.totalsWhat")}
            </th>
            <th scope="col" style={{ textAlign: "start", fontWeight: 500, padding: 4 }}>
              {t("data.added.totalsStated")}
            </th>
            <th scope="col" style={{ textAlign: "start", fontWeight: 500, padding: 4 }}>
              {t("data.added.totalsFound")}
            </th>
          </tr>
        </thead>
        <tbody>
          {added.totals.map((x, i) => {
            const s = status(x);
            return (
              // Two lines: on a phone four columns would break the figures.
              <Fragment key={i}>
                <tr style={{ borderTop: `1px solid ${token("line")}`, verticalAlign: "top" }}>
                  <th
                    scope="row"
                    style={{
                      textAlign: "start",
                      fontWeight: 500,
                      padding: "6px 4px 6px 0",
                      overflowWrap: "anywhere",
                    }}
                  >
                    {what(x.what)}
                  </th>
                  <td style={{ padding: 6, overflowWrap: "anywhere" }}>
                    <bdi>{f.money(x.stated, x.currency)}</bdi>
                  </td>
                  <td style={{ padding: 6, overflowWrap: "anywhere" }}>
                    {x.found === null ? "—" : <bdi>{f.money(x.found, x.currency)}</bdi>}
                  </td>
                </tr>
                <tr>
                  <td
                    colSpan={3}
                    style={{
                      padding: "0 0 6px",
                      color: token(s.tone),
                      fontWeight: 600,
                      overflowWrap: "anywhere",
                    }}
                  >
                    <span aria-hidden="true">{s.icon} </span>
                    {s.text}
                  </td>
                </tr>
              </Fragment>
            );
          })}
        </tbody>
      </table>
      {added.totals_confirmed && (
        <Note tone="soft" role="status">
          {t("data.added.totalsConfirmed")}
        </Note>
      )}
      {added.totals_key !== null && !added.totals_confirmed && canManage && (
        <Box>
          <ActionButton
            disabled={answering}
            onClick={() => {
              if (added.totals_key !== null) onConfirm(added.totals_key);
            }}
          >
            {t("data.added.confirmTotals")}
          </ActionButton>
        </Box>
      )}
    </Stack>
  );
}

/** The preview of a batch: what the assistant said, its rows, and the totals. */
export function AddedPreview({
  imp,
  added,
  canManage,
  loading,
  failed,
}: {
  /** The import as its own request gave it (with the rows). */
  imp: Import;
  added: AddedBatch;
  canManage: boolean;
  /** The rows are still being read. */
  loading: boolean;
  failed: boolean;
}) {
  const { t } = useTranslation();
  const answer = useAnswerAdded(imp.id);
  const [all, setAll] = useState(false);
  const rows = added.rows;
  const ofProperty = imp.institution === "manual";
  const fold = rows.length > FOLDED_ROWS && !all;
  const shown = fold ? rows.filter((r, i) => i < FOLDED_ROWS || needsAnswer(r)) : rows;
  const send =
    (number: number) =>
    (a: { answer: "leave_out" | "reset" | "same" | "different"; other?: string }) => {
      answer.mutate({
        answers: [
          {
            rows: [number],
            answer: a.answer,
            ...(a.other === undefined ? {} : { other: a.other }),
          },
        ],
      });
    };
  return (
    <Stack gap={10}>
      {added.rows_seen !== null && (
        <Text fz={14}>
          {t("data.added.saw", { count: added.rows_seen, sent: added.rows_sent })}
        </Text>
      )}
      {added.document_from !== null && added.document_to !== null && (
        <Text fz={14} c={token("muted")}>
          {t("data.added.documentPeriod", {
            from: formatDate(added.document_from),
            to: formatDate(added.document_to),
          })}
        </Text>
      )}
      {imp.period_from !== null && imp.period_to !== null && (
        <Note tone="soft">
          {t("data.added.covers", {
            from: formatDate(imp.period_from),
            to: formatDate(imp.period_to),
          })}
        </Note>
      )}
      {added.rows_left_out > 0 && (
        <Text fz={14} c={token("muted")}>
          {t("data.added.leftOutCount", { count: added.rows_left_out })}
        </Text>
      )}
      {failed && !loading && rows.length === 0 && added.rows_sent > 0 && (
        <Note tone="loss" role="alert">
          {t("data.errors.unknown")}
        </Note>
      )}
      {loading && rows.length === 0 && added.rows_sent > 0 ? (
        <Skeleton h={90} radius={12} />
      ) : (
        <Box
          component="ul"
          aria-label={t("data.added.rowsTitle")}
          m={0}
          p={0}
          style={{ display: "flex", flexDirection: "column", gap: 8 }}
        >
          {shown.map((row) => (
            <RowView
              key={row.number}
              row={row}
              ofProperty={ofProperty}
              canManage={canManage}
              answering={answer.isPending}
              send={send(row.number)}
            />
          ))}
        </Box>
      )}
      {rows.length > FOLDED_ROWS && (
        <UnstyledButton
          mih={44}
          fz={14}
          fw={600}
          c={token("link")}
          aria-expanded={all}
          onClick={() => {
            setAll((v) => !v);
          }}
          style={{ textAlign: "start" }}
        >
          {all ? t("data.added.showFewer") : t("data.added.showAll", { count: rows.length })}
        </UnstyledButton>
      )}
      <Totals
        added={added}
        ofProperty={ofProperty}
        canManage={canManage}
        answering={answer.isPending}
        onConfirm={(key) => {
          answer.mutate({ answers: [], confirm_totals: key });
        }}
      />
      <ErrorNote error={answer.error} />
      <Text fz={13} c={token("muted")}>
        {t("data.added.correctLine")}
      </Text>
    </Stack>
  );
}
