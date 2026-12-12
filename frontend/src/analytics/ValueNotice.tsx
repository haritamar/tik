import { Anchor, Collapse, Stack, Text, UnstyledButton } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { formatDate } from "../lib/format";
import { NoteText, SecurityLink } from "../pages/dataPage/Notice";
import { token } from "../theme/theme";
import type { ApproximateEntry } from "./Approximate";
import type { SummaryOut } from "./queries";

/** The security's name without the number the server appends: "Fund (1234567)" is "Fund". */
export const plainName = (name: string): string => name.replace(/ \([^()]*\)$/, "");

/** At most this many lines of old prices and rates show; the rest are behind a toggle. */
const VISIBLE_LINES = 3;

export type NameItem = { key: string | number; name: string; node?: ReactNode };

/** More names than this are cut to the first two and "and N more" (until the toggle opens). */
export const MOST_NAMES = 3;
const SHOWN_NAMES = 2;

/**
 * Names, each in its own `<bdi>` (or the node given for it, a link) with the comma that follows
 * it kept in the same span, so a line never starts with a comma. `collapsed` cuts a long list
 * to its first two names and "and N more"; exactly three names are all shown.
 */
export function NameList({
  items,
  collapsed = false,
}: {
  items: readonly NameItem[];
  collapsed?: boolean;
}) {
  const { t } = useTranslation();
  const cut = collapsed && items.length > MOST_NAMES;
  const shown = cut ? items.slice(0, SHOWN_NAMES) : items;
  return (
    <>
      {shown.map((item, i) => (
        <span key={item.key}>
          {item.node ?? <bdi>{item.name}</bdi>}
          {i < shown.length - 1 && ", "}
        </span>
      ))}
      {cut && ` ${t("analytics.andMore", { count: items.length - SHOWN_NAMES })}`}
    </>
  );
}

export type OutdatedEntry = SummaryOut["outdated"][number];

/** An account counted at its last known value: its name, the day it is from (or that a report was
 * left out) and why. */
function OutdatedText({ entry, name }: { entry: OutdatedEntry; name: string }) {
  const { t } = useTranslation();
  return (
    <Text fz={14} c={token("warn")} data-fb="outdated">
      <Trans
        t={t}
        i18nKey={entry.without_report ? "analytics.reportLeftOut" : "analytics.outdated"}
        values={{ date: formatDate(entry.as_of) }}
        components={{ account: <NameList items={[{ key: entry.account_id, name }]} /> }}
      />{" "}
      <NoteText note={entry.reason} />
    </Text>
  );
}

/** The kinds said under the number, and how each is worded: an old price or rate, and a price held
 * for want of an earlier one (what was paid, or a later first price). */
const LINE_KEYS = {
  last_price: "analytics.lastPrice",
  last_rate: "analytics.lastRate",
  cost: "analytics.heldCost",
  first_price: "analytics.heldFirstPrice",
} as const;

type LineKind = keyof typeof LINE_KEYS;
type Line = { kind: LineKind; asOf: string; entries: ApproximateEntry[] };

const isLineKind = (kind: ApproximateEntry["kind"]): kind is LineKind => kind in LINE_KEYS;

/** What `days` rest on: one line for the entries of a kind that share a day; the oldest first. */
function linesOf(entries: readonly ApproximateEntry[], days: ReadonlySet<string>): Line[] {
  const lines: Line[] = [];
  for (const e of entries) {
    const { kind } = e;
    if (!isLineKind(kind) || e.as_of == null || !days.has(e.last)) continue;
    const asOf = e.as_of;
    const line = lines.find((l) => l.kind === kind && l.asOf === asOf);
    if (line) line.entries.push(e);
    else lines.push({ kind, asOf, entries: [e] });
  }
  return lines.sort((a, b) => a.asOf.localeCompare(b.asOf) || a.kind.localeCompare(b.kind));
}

function LineText({ line, expanded }: { line: Line; expanded: boolean }) {
  const { t } = useTranslation();
  const date = formatDate(line.asOf);
  const items: NameItem[] =
    line.kind === "last_rate"
      ? line.entries.map((e) => ({ key: e.name, name: e.name }))
      : line.entries.map((e) => ({
          key: `${String(e.security_id)}-${e.name}`,
          name: plainName(e.name),
          node: <SecurityLink id={e.security_id ?? null}>{plainName(e.name)}</SecurityLink>,
        }));
  return (
    <Trans
      t={t}
      i18nKey={LINE_KEYS[line.kind]}
      count={line.entries.length}
      values={{ date }}
      components={{ names: <NameList items={items} collapsed={!expanded} /> }}
    />
  );
}

/**
 * What the value on this page rests on that is out of date, said right under the number, with
 * the date always shown: the last known price of each security (named, linking to its details,
 * the securities that share a day on one line), what was paid for it or its first price when
 * nothing priced it before, and the last known exchange rate of each currency, used on the
 * page's end day (or the day an outdated account is counted at); and the accounts the total can't count ("Without
 * NAME") or counts at their last known value (each with its date and why), and the securities
 * whose currency is being checked: those always show.
 * At most three lines of old prices show, the oldest day first (so the
 * oldest is never hidden); a toggle shows the rest. A link to Data, where prices are refreshed.
 * Nothing when there is nothing to say.
 */
export function ValueNotice({
  entries,
  end,
  without = [],
  outdated = [],
  accounts = [],
}: {
  entries: readonly ApproximateEntry[];
  /** The day the number is for: only what that day rests on is said here. */
  end: string;
  /** The accounts the total can't count. */
  without?: readonly { id: number; name: string }[];
  /** The accounts counted at their last known value. */
  outdated?: readonly OutdatedEntry[];
  /** Where the outdated accounts' names come from. */
  accounts?: readonly { id: number; display_name: string }[];
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  // An outdated account counts at an earlier day's value: what that day rests on counts too.
  const days = new Set([end, ...outdated.map((o) => o.as_of)]);
  const lines = linesOf(entries, days);
  const checked = entries.filter((e) => e.kind === "currency_checked" && days.has(e.last));
  if (lines.length === 0 && checked.length === 0 && without.length === 0 && outdated.length === 0)
    return null;
  const shown = lines.slice(0, VISIBLE_LINES);
  const rest = lines.slice(VISIBLE_LINES);
  const text = (line: Line) => (
    <Text key={`${line.kind}-${line.asOf}`} fz={14} c={token("warn")} data-fb="last-known">
      <LineText line={line} expanded={open} />
    </Text>
  );
  const longest = Math.max(0, ...lines.map((l) => l.entries.length));
  const hidden = rest.length > 0 || longest > MOST_NAMES;
  return (
    <Stack gap={2} data-fb="value-notice">
      {without.length > 0 && (
        <Text fz={14} fw={600} c={token("warn")} role="alert">
          <Trans
            t={t}
            i18nKey="analytics.without"
            components={{
              names: <NameList items={without.map((a) => ({ key: a.id, name: a.name }))} />,
            }}
          />
        </Text>
      )}
      {outdated.map((o) => (
        <OutdatedText
          key={o.account_id}
          entry={o}
          name={accounts.find((a) => a.id === o.account_id)?.display_name ?? String(o.account_id)}
        />
      ))}
      {checked.length > 0 && (
        <Text component="div" fz={14} c={token("warn")} data-fb="currency-checked">
          <Trans
            t={t}
            i18nKey="analytics.currencyChecked"
            count={checked.length}
            components={{
              names: (
                <NameList
                  items={checked.map((e) => ({
                    key: `${String(e.security_id)}-${e.name}`,
                    name: plainName(e.name),
                    node: (
                      <SecurityLink id={e.security_id ?? null}>{plainName(e.name)}</SecurityLink>
                    ),
                  }))}
                />
              ),
            }}
          />
        </Text>
      )}
      {shown.map(text)}
      {hidden && (
        <>
          <Collapse expanded={open}>
            <Stack gap={2}>{rest.map(text)}</Stack>
          </Collapse>
          <UnstyledButton
            fz={14}
            fw={600}
            c={token("link")}
            aria-expanded={open}
            onClick={() => {
              setOpen((o) => !o);
            }}
            style={{ textAlign: "start" }}
          >
            {open ? t("analytics.showFewer") : t("analytics.showAll")}
          </UnstyledButton>
        </>
      )}
      {(lines.length > 0 || outdated.length > 0) && (
        <Anchor href="#/data" c={token("link")} fz={14} fw={600}>
          {t(lines.length > 0 ? "analytics.updatePrices" : "analytics.toData")}
        </Anchor>
      )}
    </Stack>
  );
}
