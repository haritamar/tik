import { Box, Text, UnstyledButton } from "@mantine/core";
import { type CSSProperties, type ReactNode, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../../lib/format";
import {
  FromDocument,
  Said,
  useActionWord,
  useFigures,
  useTotalWord,
} from "../../pages/dataPage/addedParts";
import { ActionButton, Note } from "../../pages/dataPage/ui";
import { token } from "../../theme/theme";
import { type AskedAlike, ROWS_KEY, type RowsAnswer, type ViewNote, type ViewRow } from "./answer";
import type { ViewState } from "./host";

/** With more rows than this, those that need nothing are folded: the chat goes on below. */
export const FOLDED = 12;

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const AMOUNTS = new Set(["amount", "typed_amount", "total_amount", "price"]);
/** How long the assistant has to open tik before the address shows. It may be asking the person. */
export const OPENS_MS = 4000;
/** An amount longer than this may break, so that no row is wider than the chat. */
const LONG_AMOUNT = 16;
const cell: CSSProperties = { padding: "8px 6px 2px", textAlign: "start", verticalAlign: "top" };

/** A note of tik's in the person's language: the view's own wording, the app's, or tik's English. */
function NoteLine({ note }: { note: ViewNote }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const currency = typeof note.params.currency === "string" ? note.params.currency : "ILS";
  const values = Object.fromEntries(
    Object.entries(note.params).map(([key, value]) => [
      key,
      typeof value !== "string"
        ? value
        : ISO_DATE.test(value)
          ? formatDate(value)
          : AMOUNTS.has(key)
            ? formatMoney(value, currency, language, { amount: "single" })
            : value,
    ]),
  );
  return (
    <Note tone={note.code === "compared_in_tik" ? "soft" : "warn"}>
      {t([`connector.preview.notes.${note.code}`, `notes.${note.code}`], {
        ...values,
        defaultValue: note.text,
      })}
    </Note>
  );
}

/** What a row may be the same as, in a line. */
function Alike({ of }: { of: AskedAlike }) {
  const { t } = useTranslation();
  const f = useFigures();
  const what =
    of.property_item !== null
      ? t(`data.propertyItems.${of.property_item}`, { defaultValue: of.property_item })
      : t(`data.types.${of.action}`, { defaultValue: of.action });
  const parts: ReactNode[] = [
    <bdi key="day">{formatDate(of.day)}</bdi>,
    what,
    of.security !== null && <Said key="security">{of.security}</Said>,
    of.units !== null && <bdi key="units">{f.units(of.units)}</bdi>,
    <bdi key="amount">{f.money(of.amount, of.currency)}</bdi>,
  ].filter((part) => part !== false);
  return (
    <Text fz={13} c={token("warn")}>
      <span aria-hidden="true">? </span>
      {t("connector.preview.alike")}: {parts.map((part, i) => [i > 0 && " · ", part])} (
      {t(`connector.preview.where.${of.where}`)})
    </Text>
  );
}

function Row({
  row,
  ofProperty,
  alike,
}: {
  row: ViewRow;
  ofProperty: boolean;
  alike: AskedAlike[];
}) {
  const { t } = useTranslation();
  const f = useFigures();
  const action = useActionWord(ofProperty);
  const field = (key: string) => t(`data.added.fields.${key === "date" ? "day" : key}`);
  const currency = row.currency ?? null;
  const details: [string, ReactNode][] = [];
  if (row.quantity !== undefined) details.push(["quantity", <bdi>{f.units(row.quantity)}</bdi>]);
  if (row.price !== undefined) details.push(["price", <bdi>{f.price(row.price, currency)}</bdi>]);
  if (row.fee !== undefined) details.push(["fee", <bdi>{f.money(row.fee, currency)}</bdi>]);
  if (row.tax !== undefined) details.push(["tax", <bdi>{f.money(row.tax, currency)}</bdi>]);
  if (row.through !== undefined)
    details.push([
      "through",
      t(`data.added.through.${row.through}`, { defaultValue: row.through }),
    ]);
  if (row.note !== undefined) details.push(["note", <Said>{row.note}</Said>]);
  const unclear = row.unclear ?? [];
  return (
    <tbody style={{ borderTop: `1px solid ${token("line")}` }}>
      <tr>
        <th scope="row" style={{ ...cell, fontWeight: 500, color: token("muted") }}>
          {row.number}
        </th>
        <td style={{ ...cell, whiteSpace: "nowrap" }}>
          {row.day === undefined ? "—" : <bdi>{formatDate(row.day)}</bdi>}
        </td>
        <td style={{ ...cell, overflowWrap: "anywhere" }}>
          {action(row.action ?? null)}
          {(row.name ?? row.security) !== undefined && (
            <Text fz={13} c={token("muted")}>
              {row.name !== undefined && <Said>{row.name}</Said>}{" "}
              {row.security !== undefined && <bdi dir="ltr">{row.security}</bdi>}
            </Text>
          )}
        </td>
        <td
          style={{
            ...cell,
            textAlign: "end",
            fontWeight: 600,
            ...((row.amount?.length ?? 0) > LONG_AMOUNT
              ? { overflowWrap: "anywhere" }
              : { whiteSpace: "nowrap" }),
          }}
        >
          {row.amount === undefined ? "—" : <bdi>{f.money(row.amount, currency)}</bdi>}
          {row.amount !== undefined && currency === null && (
            <Text fz={12} c={token("muted")}>
              {field("currency")}: —
            </Text>
          )}
        </td>
      </tr>
      <tr>
        <td />
        <td colSpan={3} style={{ padding: "0 6px 8px", overflowWrap: "anywhere" }}>
          <Box style={{ display: "flex", flexDirection: "column", gap: 4 }}>
            {details.length > 0 && (
              <Text fz={13} c={token("muted")}>
                {details.map(([key, value], i) => (
                  <span key={key}>
                    {i > 0 && " · "}
                    {field(key)}: {value}
                  </span>
                ))}
              </Text>
            )}
            {row.source_text !== undefined && <FromDocument text={row.source_text} />}
            {unclear.length > 0 && (
              <Text fz={13} fw={600} c={token("warn")}>
                <span aria-hidden="true">? </span>
                {t("data.added.notReadMark")}: {unclear.map(field).join(", ")}
              </Text>
            )}
            {alike.map((of, i) => (
              <Alike key={i} of={of} />
            ))}
          </Box>
        </td>
      </tr>
    </tbody>
  );
}

function Rows({
  rows,
  ofProperty,
  asked,
}: {
  rows: ViewRow[];
  ofProperty: boolean;
  asked: AskedAlike[];
}) {
  const { t } = useTranslation();
  const [all, setAll] = useState(false);
  const alikeOf = (row: ViewRow) => asked.filter((a) => a.row === row.number);
  const shown =
    rows.length > FOLDED && !all
      ? rows.filter((r, i) => i < FOLDED || r.unclear !== undefined || alikeOf(r).length > 0)
      : rows;
  const heads = ["day", "action", "amount"] as const;
  return (
    <>
      <table
        aria-label={t("data.added.rowsTitle")}
        style={{ width: "100%", borderCollapse: "collapse", fontSize: 14 }}
      >
        <thead>
          <tr style={{ color: token("muted"), fontSize: 12 }}>
            <th scope="col" style={{ ...cell, fontWeight: 500 }}>
              {t("connector.preview.rowNumber")}
            </th>
            {heads.map((key) => (
              <th
                key={key}
                scope="col"
                style={{
                  ...cell,
                  fontWeight: 500,
                  textAlign: key === "amount" ? "end" : "start",
                }}
              >
                {t(`data.added.fields.${key}`)}
              </th>
            ))}
          </tr>
        </thead>
        {shown.map((row) => (
          <Row key={row.number} row={row} ofProperty={ofProperty} alike={alikeOf(row)} />
        ))}
      </table>
      {(all || shown.length < rows.length) && (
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
    </>
  );
}

function Answer({ answer, open }: { answer: RowsAnswer; open: (url: string) => Promise<boolean> }) {
  const { t } = useTranslation();
  const f = useFigures();
  const said = answer.structuredContent;
  const view = answer._meta?.[ROWS_KEY];
  const total = useTotalWord(view?.of_property ?? false);
  const [failed, setFailed] = useState(false);
  const late = useRef<number>(undefined);
  const plain = (text: string): ViewNote => ({ code: "", params: {}, text });
  // Without the view's own part (an assistant may drop it), tik's English says it.
  const notes = view
    ? [...view.to_settle, ...view.notes]
    : [...said.to_settle, ...said.notes].map(plain);
  const rows = view?.rows ?? [];
  // What is asked about a row that isn't in the table stands below it.
  const apart = said.asked_about.filter((a) => !rows.some((r) => r.number === a.row));
  const saved = said.status === "already_saved";
  return (
    <>
      <Box>
        <Text component="h1" fz={17} fw={600} m={0} style={{ overflowWrap: "anywhere" }}>
          {/* Isolated: a name can be of the other direction. */}
          {t("connector.preview.title", {
            count: said.rows,
            account: `\u2068${said.account.name}\u2069`,
          })}
        </Text>
        {view && (
          <Text fz={14} c={token("muted")}>
            {t("connector.preview.from")} <Said>{view.source}</Said>
          </Text>
        )}
      </Box>
      <Note tone={saved ? "gain" : "soft"}>{t(`connector.preview.${said.status}`)}</Note>
      {notes.map((note, i) => (
        <NoteLine key={i} note={note} />
      ))}
      {said.totals_differ.length > 0 && (
        <Note tone="warn">
          {t("connector.preview.totalsDiffer")}
          <ul style={{ margin: 0, paddingInlineStart: 18 }}>
            {said.totals_differ.map((x, i) => (
              <li key={i}>
                {t("connector.preview.total", {
                  what: total(x.what),
                  stated: `\u2068${f.money(x.stated, x.currency)}\u2069`,
                  found: `\u2068${f.money(x.rows_come_to, x.currency)}\u2069`,
                })}
              </li>
            ))}
          </ul>
        </Note>
      )}
      {rows.length > 0 ? (
        <Rows rows={rows} ofProperty={view?.of_property ?? false} asked={said.asked_about} />
      ) : (
        <Text fz={14}>{t("connector.preview.noRows")}</Text>
      )}
      {apart.map((of, i) => (
        <Box key={i}>
          <Text fz={13} fw={600}>
            {t("data.added.row", { number: of.row })}
          </Text>
          <Alike of={of} />
        </Box>
      ))}
      {view !== undefined && rows.length > 0 && view.more_rows > 0 && (
        <Text fz={14}>{t("connector.preview.moreRows", { count: view.more_rows })}</Text>
      )}
      {said.asked_about_more > 0 && (
        <Text fz={14}>{t("connector.preview.moreAlike", { count: said.asked_about_more })}</Text>
      )}
      <Box>
        <ActionButton
          primary
          onClick={() => {
            window.clearTimeout(late.current);
            late.current = window.setTimeout(() => {
              setFailed(true);
            }, OPENS_MS);
            void open(said.approve_at).then((opened) => {
              window.clearTimeout(late.current);
              setFailed(!opened);
            });
          }}
        >
          {t(saved ? "connector.preview.openSaved" : "connector.preview.open")}
        </ActionButton>
      </Box>
      {failed && (
        <Note tone="warn" role="alert">
          {t("connector.preview.cantOpen")}{" "}
          <bdi dir="ltr" style={{ overflowWrap: "anywhere", userSelect: "all" }}>
            {said.approve_at}
          </bdi>
        </Note>
      )}
      <Text fz={13} c={token("muted")}>
        {t("connector.preview.asSent")}
      </Text>
    </>
  );
}

/** The rows an assistant just sent, inside its chat. It only shows: approving is in tik. */
export function StagedRows({
  state,
  open,
}: {
  state: ViewState;
  open: (url: string) => Promise<boolean>;
}) {
  const { t } = useTranslation();
  return (
    <Box
      component="main"
      style={{
        background: token("card"),
        padding: 14,
        display: "flex",
        flexDirection: "column",
        gap: 12,
      }}
    >
      {state.phase === "answered" && state.answer !== null ? (
        <Answer answer={state.answer} open={open} />
      ) : (
        <Text role="status" fz={14} c={token("muted")}>
          {t(
            state.phase === "refused"
              ? "connector.preview.refused"
              : state.phase === "stopped"
                ? "connector.preview.stopped"
                : "connector.preview.sending",
          )}
        </Text>
      )}
    </Box>
  );
}
