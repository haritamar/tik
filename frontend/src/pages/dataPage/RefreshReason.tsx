import { Anchor, Stack, Text } from "@mantine/core";
import { Trans, useTranslation } from "react-i18next";

import { useNotAdmin } from "../../auth/useMe";
import { token } from "../../theme/theme";
import { usePortfolioScope } from "./dataApi";
import { REASONS } from "./refreshResults";

// Why a source failed, in words, and what the user can do about it: only where it is true, and
// only what this user can do. A slow or limiting source asks to be tried later (one that refuses
// or changed won't answer differently); an Israeli mutual fund has its own way around Funder.

const RETRY = new Set(["rate_limited", "timeout", "unavailable"]);
const CHECK = new Set(["mismatch", "no_prices", "wrong_quote"]);

/** Scrolls to the Add reports section (under the fixed header) and moves focus to its title. */
function toAddReports(e: { preventDefault: () => void }) {
  e.preventDefault(); // hash routes: no change of route
  document.querySelector('[data-fb="add-reports"]')?.scrollIntoView({ behavior: "smooth" });
  const title = document.getElementById("add-title");
  if (title) {
    title.tabIndex = -1;
    title.focus({ preventScroll: true });
  }
}

/** The reason's sentence, then what the user can do. `funds`: Funder's pages of Israeli
 * mutual funds, whose price file from Maya can be added instead (not its pages of bonds). */
export function Reason({
  reason,
  funds = false,
  retry = true,
}: {
  reason: string;
  funds?: boolean;
  /** False where the message already says when it is tried again. */
  retry?: boolean;
}) {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin();
  const canRun = canManage && !notAdmin; // starts a refresh, edits a security's ticker and price
  const known = (REASONS as readonly string[]).includes(reason) ? reason : "other";
  return (
    <Stack gap={2}>
      <Text fz={14}>{t(`data.refresh.reason.${known}`)}</Text>
      {canRun && retry && RETRY.has(known) && <Text fz={14}>{t("data.refresh.advice.retry")}</Text>}
      {canRun && CHECK.has(known) && <Text fz={14}>{t("data.refresh.advice.check")}</Text>}
      {funds && canManage && (
        <Text fz={14}>
          <Trans
            t={t}
            i18nKey="data.refresh.advice.funderFile"
            components={{
              add: (
                <Anchor
                  href="#add-title"
                  c={token("link")}
                  fz={14}
                  fw={600}
                  onClick={toAddReports}
                />
              ),
            }}
          />
        </Text>
      )}
      {funds && canRun && <Text fz={14}>{t("data.refresh.advice.funderPrice")}</Text>}
    </Stack>
  );
}
