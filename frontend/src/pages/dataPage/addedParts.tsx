import { Box, Text } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { useLanguage } from "../../i18n/LanguageProvider";
import { formatMoney, formatPrice, formatUnits } from "../../lib/format";
import { token } from "../../theme/theme";

// What the previews of data an assistant prepared are made of, on Data and in the view inside the
// chat (src/connector/view/): the assistant's words, an action, a figure as it was sent. Nothing
// here asks the API, as the view can't.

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

export function useFigures() {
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
export function useActionWord(ofProperty: boolean) {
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

/** The totals that aren't of one action. */
const OF_CASH = new Set(["money_in", "money_out", "payout", "cash_start", "cash_end"]);

/** What a stated total is of, in words. */
export function useTotalWord(ofProperty: boolean) {
  const { t } = useTranslation();
  return (what: string): string =>
    t(ofProperty && !OF_CASH.has(what) ? `data.propertyItems.${what}` : `data.added.what.${what}`, {
      defaultValue: what,
    });
}
