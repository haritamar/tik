import { Drawer, UnstyledButton } from "@mantine/core";
import { type KeyboardEvent, type ReactElement, type ReactNode, useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import type { components } from "../../api/schema";
import { useNotAdmin } from "../../auth/useMe";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { token } from "../../theme/theme";
import { SecurityEdits } from "../returns/SecurityEdits";

// tik's messages reach the UI as a code and parameters (tik.notes): the wording is here, in
// both languages. A code this build doesn't know shows the server's English text instead.

export type NoteData = Pick<components["schemas"]["NoteOut"], "code" | "params" | "text">;

const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const ACCOUNT_PREFIXED: ReadonlySet<string> = new Set([
  "no_price",
  "no_rate",
  "no_rate_before",
  "no_rate_at_all",
  "no_cpi",
  "no_security",
  "history_from",
  "history_from_price",
  "history_from_rate",
  "history_from_no_rate",
  "no_price_held",
  "estimated_prices_large",
  "statements_gap",
  "statement_unpriced",
  "statement_no_rate",
  "statement_no_rate_at_all",
  "statements_wait_for_answer",
]);
const QUANTITIES = new Set(["units", "ratio"]);

/** "30.00000000" as "30": quantities come as exact decimal strings. */
export function trimZeros(value: string): string {
  return value.includes(".") ? value.replace(/\.?0+$/, "") : value;
}

/** The currency of a note's amount: shekels, unless it is of a property in another currency. */
function noteCurrency(params: NoteData["params"]): string {
  return typeof params.currency === "string" ? params.currency : "ILS";
}

/** The parameters as the text shows them: dates and amounts formatted, quantities trimmed. */
export function useNoteValues(params: NoteData["params"]): Record<string, string | number> {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const nameOf = useSecurityName();
  return Object.fromEntries(
    Object.entries(params).map(([key, value]): [string, string | number] => {
      if (typeof value !== "string") return [key, value];
      if (key === "security_name") return [key, nameOf(params.security_id, value)];
      if (key === "other_name") return [key, nameOf(params.other_id, value)];
      if (key === "month" && ISO_DATE.test(value)) return [key, formatMonth(value)];
      if (ISO_DATE.test(value)) return [key, formatDate(value)];
      if (["amount", "typed_amount", "total_amount", "old_amount", "price"].includes(key))
        return [key, formatMoney(value, noteCurrency(params), language, { amount: "single" })];
      if (key === "value" && params.field === "kind")
        return [key, t(`security.kinds.${value}`, { defaultValue: value })];
      if (key === "field") return [key, t(`securityFields.${value}`, { defaultValue: value })];
      if (key === "broker" || key === "other_broker") {
        // " (Excellence)", or nothing where the portfolio has no rows of the security.
        const names = value
          .split(", ")
          .filter(Boolean)
          .map((b) => t(`data.institutions.${b}`, { defaultValue: b }));
        return [key, names.length ? ` (${names.join(", ")})` : ""];
      }
      if (QUANTITIES.has(key)) return [key, trimZeros(value)];
      return [key, value];
    }),
  );
}

/** The security's name as a button that opens its details (ticker, currency, prices). */
export function SecurityLink({
  id,
  children,
  title,
  section,
}: {
  id: number | null;
  children?: ReactNode;
  /** The drawer's title, when the link's own text isn't the security's name. */
  title?: ReactNode;
  /** Open the details scrolled to this part. */
  section?: "fund" | undefined;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  if (id === null) return <bdi>{children}</bdi>;
  return (
    <>
      <UnstyledButton
        // A span, not a <button>: browsers lay a button out as one block, so after a name that
        // wraps, the comma or full stop would sit alone on the next line.
        component="span"
        role="button"
        tabIndex={0}
        aria-haspopup="dialog"
        onClick={() => {
          setOpen(true);
        }}
        onKeyDown={(e: KeyboardEvent<HTMLSpanElement>) => {
          if (e.key !== "Enter" && e.key !== " ") return;
          e.preventDefault(); // a space would scroll the page
          setOpen(true);
        }}
        style={{
          color: token("link"),
          textDecoration: "underline",
          font: "inherit",
          fontWeight: 600,
          textAlign: "start",
          display: "inline",
        }}
      >
        <bdi>{children}</bdi>
      </UnstyledButton>
      <Drawer
        data-fb="notice-drawer"
        opened={open}
        onClose={() => {
          setOpen(false);
        }}
        position="right"
        size="lg"
        title={<Isolated>{title ?? children}</Isolated>}
        closeButtonProps={{ "aria-label": t("returns.drawer.close") }}
      >
        <SecurityEdits securityId={id} section={section} />
      </Drawer>
    </>
  );
}

/** One message, translated; a code without wording falls back to the server's English text. */
export function NoteText({ note }: { note: NoteData }) {
  const { t, i18n } = useTranslation();
  const values = useNoteValues(note.params);
  const key = `notes.${note.code}`;
  const count = typeof note.params.count === "number" ? note.params.count : undefined;
  // A message may have its own wording for someone who can't do what it suggests (`_notAdmin`).
  const notAdmin = useNotAdmin();
  const direction = note.params.direction;
  const context = typeof direction === "string" ? direction : notAdmin ? "notAdmin" : undefined;
  const known = i18n.exists(key, {
    ...(count === undefined ? {} : { count }),
    ...(context === undefined ? {} : { context }),
  });
  if (!known)
    return (
      <span lang="en" dir="auto">
        {note.text}
      </span>
    );
  const id = typeof note.params.security_id === "number" ? note.params.security_id : null;
  // A message about two securities (same_fund) links the second as `other`.
  const otherId = typeof note.params.other_id === "number" ? note.params.other_id : null;
  const components: Record<string, ReactElement> = {
    security: <SecurityLink id={id} />,
    other: <SecurityLink id={otherId} />,
  };
  // A market problem names the account it left out (the wording itself doesn't).
  const account = ACCOUNT_PREFIXED.has(note.code) ? note.params.account : undefined;
  return (
    <>
      {typeof account === "string" && (
        <>
          <bdi>{account}</bdi>
          {": "}
        </>
      )}
      <Trans
        t={t}
        i18nKey={key}
        values={values}
        components={components}
        {...(count === undefined ? {} : { count })}
        {...(context === undefined ? {} : { context })}
      />
    </>
  );
}

/** The same message once, whatever the number of times the account said it. */
export function distinctNotes<T extends NoteData>(notes: readonly T[]): T[] {
  const seen = new Set<string>();
  return notes.filter((n) => {
    // By name: the same parameters may come in another order.
    const params = Object.entries(n.params).sort(([a], [b]) => (a < b ? -1 : 1));
    const key = `${n.code}:${JSON.stringify(params)}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
