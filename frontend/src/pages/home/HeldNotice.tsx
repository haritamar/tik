import { Anchor, Collapse, Group, Stack, Text, UnstyledButton } from "@mantine/core";
import { useId, useState } from "react";
import { useTranslation } from "react-i18next";

import type { AccountOut, SummaryOut } from "../../analytics/queries";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { heldAccounts } from "./rows";

/** The † that marks a number including an account valued to an earlier day: quiet, as the line
 * above the cards says what it means. */
export function Dagger() {
  return (
    <sup aria-hidden="true" style={{ fontSize: 15, color: token("muted") }}>
      †
    </sup>
  );
}

/**
 * One line for the page, above the cards: some figures include accounts valued to an earlier
 * day (each marked †). Details lists each account with that day, says which have no gain or loss
 * in this year's change (known only before 1 January), and links to Data. Nothing when there are
 * none.
 */
export function HeldNotice({
  summary,
  accounts,
}: {
  summary: SummaryOut;
  accounts: readonly AccountOut[];
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const id = useId();
  const held = heldAccounts(summary);
  if (held.length === 0) return null;
  const names = new Map(accounts.map((a) => [a.id, a.display_name]));
  const january = `${summary.end.slice(0, 4)}-01-01`;
  return (
    <Stack gap={4} role="note" data-fb="held-notice">
      <Group gap={8} wrap="wrap" align="center">
        <Text fz={13} c={token("muted")} style={{ flex: "1 1 220px" }}>
          † {t("home.heldLine", { count: held.length })}
        </Text>
        <UnstyledButton
          onClick={() => {
            setOpen((o) => !o);
          }}
          aria-expanded={open}
          aria-controls={id}
          fz={13}
          fw={600}
          c={token("link")}
          style={{ minHeight: 44, paddingInline: 8 }}
        >
          {open ? t("home.heldHide") : t("home.heldDetails")}
        </UnstyledButton>
      </Group>
      <Collapse expanded={open} id={id}>
        <Stack
          gap={2}
          p="8px 14px"
          style={{ background: token("card"), borderRadius: 12 }}
          data-fb="held-list"
        >
          {held.map((line, i) => {
            const valuedTo = line.valued_to ?? "";
            const name =
              line.account_id === null
                ? ""
                : (names.get(line.account_id) ?? String(line.account_id));
            return (
              <Text key={line.account_id ?? `line-${String(i)}`} fz={13} py={4}>
                <b style={{ fontWeight: 600 }}>
                  <bdi>{name}</bdi>
                </b>{" "}
                ·{" "}
                <span style={{ color: token("muted") }}>
                  {t("home.heldValuedTo", { date: formatDate(valuedTo) })}
                  {valuedTo < january && ` · ${t("home.heldNoGainThisYear")}`}
                </span>
              </Text>
            );
          })}
          <Anchor
            href="#/data"
            fz={13}
            fw={600}
            c={token("link")}
            style={{ minHeight: 32, display: "inline-flex", alignItems: "center" }}
          >
            {t("home.heldToData")}
          </Anchor>
        </Stack>
      </Collapse>
    </Stack>
  );
}
