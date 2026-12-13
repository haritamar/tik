import { Collapse, Stack, Text, UnstyledButton } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { formatDate } from "../lib/format";
import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";
import type { ReturnsOut } from "./queries";
import { useSecurityName } from "./securityNames";

export type ApproximateEntry = ReturnsOut["approximate"][number];

/** A security's name without the number the server appends: "Fund (1234567)" is "Fund". */
export const plainName = (name: string): string => name.replace(/ \([^()]*\)$/, "");

/** An entry's name as it is shown, with the security's number after it. */
function entryName(e: ApproximateEntry, nameOf: (id: unknown, reported: string) => string) {
  const reported = plainName(e.name);
  return e.what === "price"
    ? nameOf(e.security_id, reported) + e.name.slice(reported.length)
    : e.name;
}

/** "01/2022" from an ISO date. */
const monthYear = (iso: string) => `${iso.slice(5, 7)}/${iso.slice(0, 4)}`;

/**
 * What a response estimated, grouped by security or currency: one warning line (securities and
 * currencies counted apart), and a line per entry behind a toggle. Nothing when empty.
 */
export function Approximate({ entries }: { entries: readonly ApproximateEntry[] }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const nameOf = useSecurityName();
  if (entries.length === 0) return null;
  const securities = new Set(entries.filter((e) => e.what === "price").map((e) => e.name)).size;
  const currencies = new Set(entries.filter((e) => e.what === "rate").map((e) => e.name)).size;
  return (
    <Stack gap={4}>
      <Text fz={14} c={token("warn")}>
        {securities > 0 && `${t("analytics.approxPrices", { count: securities })} `}
        {currencies > 0 && `${t("analytics.approxRates", { count: currencies })} `}
        <UnstyledButton
          fz={14}
          fw={600}
          c={token("link")}
          aria-expanded={open}
          onClick={() => {
            setOpen((o) => !o);
          }}
        >
          {open ? t("analytics.hideDetails") : t("analytics.showDetails")}
        </UnstyledButton>
      </Text>
      <Collapse expanded={open}>
        <Stack gap={4}>
          {entries.map((e) => (
            <Text key={`${e.what}-${e.name}-${e.kind}-${e.as_of ?? ""}`} fz={13} c={token("muted")}>
              <Isolated>{entryName(e, nameOf)}</Isolated>
              {": "}
              {t(`analytics.approxKinds.${e.kind}`, {
                date: e.as_of ? formatDate(e.as_of) : "",
              })}
              , {t("analytics.approxDays", { count: e.days })}, {monthYear(e.first)}–
              {monthYear(e.last)}
            </Text>
          ))}
        </Stack>
      </Collapse>
    </Stack>
  );
}
